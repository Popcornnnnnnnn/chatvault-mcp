// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Minimal ScreenCaptureKit + Vision probe for the zero-key-access fallback spike.
// It captures a single chat window, never activates or brings it forward, and
// emits metadata only unless --show-text is passed explicitly. Window titles,
// session lists, avatars and the composer are never read or printed.
//
// Build:
//   swiftc -parse-as-library -O tools/sck_ocr_probe.swift -o /tmp/sck-ocr-probe

import AppKit
import CoreGraphics
import CryptoKit
import Darwin
import Foundation
import ScreenCaptureKit
import Vision

let defaultBundleID = "com.tencent.xinWeChat"
let defaultViewport: (left: Double, top: Double, right: Double, bottom: Double) = (0.34, 0.08, 0.932, 0.77)
let blackLumaLimit = 24

enum HelperError: String, Error {
    case invalidArgs = "invalid_args"
    case permissionDenied = "permission_denied"
    case windowNotFound = "window_not_found"
    case unavailable = "unavailable"
}

struct Options {
    var help = false
    var json = false
    var checkPermission = false
    var requestPermission = false
    var listWindows = false
    var captureFrame = false
    var ocr = false
    var watch = false
    var showText = false
    var windowID: UInt32?
    var bundleID: String?
    var viewport: (left: Double, top: Double, right: Double, bottom: Double) = defaultViewport
    var intervalMs = 2000
    var maxPolls = 1
}

struct FrameInfo {
    let image: CGImage
    let widthPx: Int
    let heightPx: Int
    let widthPt: Double
    let heightPt: Double
    let scale: Double
    let pixelHash: String
    let blackRatio: Double
}

func emit(_ object: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else { return }
    var line = data
    line.append(0x0A)
    try? FileHandle.standardOutput.write(contentsOf: line)
}

func printUsage() {
    let usage = """
    Usage: sck-ocr-probe <mode> [options]
      --check-permission          Print {"screen_recording": bool} without prompting
      --request-permission        Ask macOS for Screen Recording permission (explicit only)
      --list-windows              List matching window ids and sizes (no titles)
      --capture-frame             Capture window and print frame metadata only
      --ocr                       Capture window, crop viewport, print Vision OCR boxes
      --watch                     Poll in-process with a cached SCContentFilter
      --window-id <id>            Target a specific CGWindowID
      --bundle-id <id>            Target the largest window of an app bundle
      --viewport l,t,r,b          Normalized crop, default \(defaultViewport.left),\(defaultViewport.top),\(defaultViewport.right),\(defaultViewport.bottom)
      --show-text                 Emit OCR text (default redacts it)
      --interval-ms <ms>          Watch poll interval, default 2000
      --max-polls <n>             Watch poll count, default 1
      --json                      JSON output (always on for machine modes)
    """
    FileHandle.standardError.write(Data((usage + "\n").utf8))
}

func parseOptions() throws -> Options {
    var options = Options()
    let args = Array(CommandLine.arguments.dropFirst())
    var index = 0
    while index < args.count {
        let arg = args[index]
        switch arg {
        case "--help", "-h":
            options.help = true
        case "--json":
            options.json = true
        case "--check-permission":
            options.checkPermission = true
        case "--request-permission":
            options.requestPermission = true
        case "--list-windows":
            options.listWindows = true
        case "--capture-frame":
            options.captureFrame = true
        case "--ocr":
            options.ocr = true
        case "--watch":
            options.watch = true
        case "--show-text":
            options.showText = true
        case "--window-id":
            index += 1
            guard index < args.count, let value = UInt32(args[index]) else { throw HelperError.invalidArgs }
            options.windowID = value
        case "--bundle-id":
            index += 1
            guard index < args.count, !args[index].isEmpty else { throw HelperError.invalidArgs }
            options.bundleID = args[index]
        case "--viewport":
            index += 1
            guard index < args.count else { throw HelperError.invalidArgs }
            let parts = args[index].split(separator: ",").compactMap { Double($0) }
            guard parts.count == 4,
                  parts[0] >= 0, parts[0] < parts[2], parts[2] <= 1,
                  parts[1] >= 0, parts[1] < parts[3], parts[3] <= 1 else {
                throw HelperError.invalidArgs
            }
            options.viewport = (parts[0], parts[1], parts[2], parts[3])
        case "--interval-ms":
            index += 1
            guard index < args.count, let value = Int(args[index]), value >= 0 else { throw HelperError.invalidArgs }
            options.intervalMs = value
        case "--max-polls":
            index += 1
            guard index < args.count, let value = Int(args[index]), value >= 1 else { throw HelperError.invalidArgs }
            options.maxPolls = value
        default:
            throw HelperError.invalidArgs
        }
        index += 1
    }
    return options
}

func rgbaBuffer(from image: CGImage) -> [UInt8]? {
    let width = image.width
    let height = image.height
    guard width > 0, height > 0 else { return nil }
    var data = [UInt8](repeating: 0, count: width * height * 4)
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue
    let ok = data.withUnsafeMutableBytes { raw -> Bool in
        guard let base = raw.baseAddress,
              let context = CGContext(
                  data: base,
                  width: width,
                  height: height,
                  bitsPerComponent: 8,
                  bytesPerRow: width * 4,
                  space: colorSpace,
                  bitmapInfo: bitmapInfo
              ) else { return false }
        // Without a flip, memory row 0 matches the top row of the image, which
        // aligns with Vision's top-left converted boxes and viewport cropping.
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    return ok ? data : nil
}

func sha256Hex(_ data: Data) -> String {
    let digest = SHA256.hash(data: data)
    return digest.map { String(format: "%02x", $0) }.joined()
}

func blackRatio(_ rgba: [UInt8], width: Int, height: Int) -> Double {
    let total = width * height
    guard total > 0 else { return 0 }
    let step = max(1, total / 65_536)
    var dark = 0
    var sampled = 0
    var index = 0
    while index < total {
        let base = index * 4
        let r = Int(rgba[base])
        let g = Int(rgba[base + 1])
        let b = Int(rgba[base + 2])
        let luma = (299 * r + 587 * g + 114 * b) / 1000
        if luma < blackLumaLimit { dark += 1 }
        sampled += 1
        index += step
    }
    return sampled > 0 ? Double(dark) / Double(sampled) : 0
}

func cropViewport(
    _ image: CGImage,
    viewport: (left: Double, top: Double, right: Double, bottom: Double)
) -> CGImage? {
    let width = Double(image.width)
    let height = Double(image.height)
    guard width > 0, height > 0 else { return nil }
    let left = min(max(viewport.left, 0), 1)
    let right = min(max(viewport.right, left + 0.001), 1)
    let top = min(max(viewport.top, 0), 1)
    let bottom = min(max(viewport.bottom, top + 0.001), 1)
    let x = (left * width).rounded()
    let y = (top * height).rounded()
    let w = max(1, min(width - x, ((right - left) * width).rounded()))
    let h = max(1, min(height - y, ((bottom - top) * height).rounded()))
    let rect = CGRect(x: x, y: y, width: w, height: h)
    return image.cropping(to: rect) ?? image
}

func sampleBackground(rgba: [UInt8], width: Int, height: Int, box: CGRect) -> (Int, Int, Int) {
    let minX = max(0, Int((box.minX * Double(width)).rounded()))
    let maxX = min(width - 1, Int((box.maxX * Double(width)).rounded()))
    let minY = max(0, Int((box.minY * Double(height)).rounded()))
    let maxY = min(height - 1, Int((box.maxY * Double(height)).rounded()))
    var reds: [Int] = []
    var greens: [Int] = []
    var blues: [Int] = []
    let columns = 5
    let rows = 3
    for row in 0..<rows {
        for column in 0..<columns {
            let px = minX + (maxX - minX) * column / max(1, columns - 1)
            let py = minY + (maxY - minY) * row / max(1, rows - 1)
            let base = (py * width + px) * 4
            let r = Int(rgba[base])
            let g = Int(rgba[base + 1])
            let b = Int(rgba[base + 2])
            let luma = (299 * r + 587 * g + 114 * b) / 1000
            if luma > 40 {
                reds.append(r)
                greens.append(g)
                blues.append(b)
            }
        }
    }
    if reds.isEmpty {
        let px = (minX + maxX) / 2
        let py = (minY + maxY) / 2
        let base = (py * width + px) * 4
        return (Int(rgba[base]), Int(rgba[base + 1]), Int(rgba[base + 2]))
    }
    func median(_ values: [Int]) -> Int {
        let sorted = values.sorted()
        return sorted[sorted.count / 2]
    }
    return (median(reds), median(greens), median(blues))
}

func classifySide(_ rgb: (Int, Int, Int)) -> String {
    let (r, g, b) = rgb
    if g >= 80 && g - max(r, b) >= 18 { return "right" }
    return "left"
}

func runOCR(image: CGImage, showText: Bool) throws -> [[String: Any]] {
    guard let rgba = rgbaBuffer(from: image) else { return [] }
    let width = image.width
    let height = image.height
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    try handler.perform([request])
    var boxes: [[String: Any]] = []
    for observation in request.results ?? [] {
        guard let candidate = observation.topCandidates(1).first else { continue }
        let trimmed = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }
        let bb = observation.boundingBox
        let x = Double(bb.origin.x)
        let y = Double(1.0 - bb.origin.y - bb.height)
        let w = Double(bb.width)
        let h = Double(bb.height)
        let topLeft = CGRect(x: x, y: y, width: w, height: h)
        let background = sampleBackground(rgba: rgba, width: width, height: height, box: topLeft)
        let side = classifySide(background)
        let textOut = showText ? trimmed : "[redacted:\(trimmed.count)]"
        boxes.append([
            "text": textOut,
            "confidence": Double(candidate.confidence),
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "side": side,
            "background_rgb": [background.0, background.1, background.2],
        ])
    }
    return boxes
}

func analyze(_ image: CGImage, windowFrame: CGRect) -> FrameInfo? {
    guard let rgba = rgbaBuffer(from: image) else { return nil }
    let width = image.width
    let height = image.height
    let hash = sha256Hex(Data(rgba))
    let ratio = blackRatio(rgba, width: width, height: height)
    let widthPt = Double(windowFrame.width)
    let heightPt = Double(windowFrame.height)
    let scale = widthPt > 0 ? Double(width) / widthPt : 2.0
    return FrameInfo(
        image: image,
        widthPx: width,
        heightPx: height,
        widthPt: widthPt,
        heightPt: heightPt,
        scale: scale,
        pixelHash: hash,
        blackRatio: ratio
    )
}

func frameDictionary(_ info: FrameInfo) -> [String: Any] {
    [
        "width_px": info.widthPx,
        "height_px": info.heightPx,
        "width_pt": info.widthPt,
        "height_pt": info.heightPt,
        "scale": info.scale,
        "pixel_hash": info.pixelHash,
        "black_ratio": info.blackRatio,
    ]
}

@MainActor
func makeConfiguration(for window: SCWindow) -> SCStreamConfiguration {
    let config = SCStreamConfiguration()
    let screenScale = NSScreen.screens.first { $0.frame.intersects(window.frame) }?.backingScaleFactor ?? 2.0
    let scale = max(Double(screenScale), 2.0)
    config.width = max(1, Int((Double(window.frame.width) * scale).rounded()))
    config.height = max(1, Int((Double(window.frame.height) * scale).rounded()))
    config.showsCursor = false
    config.capturesAudio = false
    return config
}

func findWindow(options: Options) async throws -> SCWindow {
    let content: SCShareableContent
    do {
        content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
    } catch {
        throw HelperError.permissionDenied
    }
    if let windowID = options.windowID {
        guard let match = content.windows.first(where: { $0.windowID == windowID }) else {
            throw HelperError.windowNotFound
        }
        return match
    }
    let bundle = options.bundleID ?? defaultBundleID
    let candidates = content.windows.filter { window in
        guard let application = window.owningApplication else { return false }
        return application.bundleIdentifier == bundle && window.frame.width > 0 && window.frame.height > 0
    }
    guard let best = candidates.max(by: {
        ($0.frame.width * $0.frame.height) < ($1.frame.width * $1.frame.height)
    }) else {
        throw HelperError.windowNotFound
    }
    return best
}

func listWindows(options: Options) async throws {
    let content: SCShareableContent
    do {
        content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
    } catch {
        throw HelperError.permissionDenied
    }
    let bundle = options.bundleID ?? defaultBundleID
    var matches: [[String: Any]] = []
    for window in content.windows {
        guard let application = window.owningApplication,
              application.bundleIdentifier == bundle,
              window.frame.width > 0,
              window.frame.height > 0 else { continue }
        matches.append([
            "window_id": Int(window.windowID),
            "width_pt": Double(window.frame.width),
            "height_pt": Double(window.frame.height),
            "onscreen": window.isOnScreen,
        ])
    }
    emit(["status": "ok", "windows": matches])
}

func ocrPayload(image: CGImage, info: FrameInfo, options: Options) throws -> [String: Any] {
    guard let cropped = cropViewport(image, viewport: options.viewport) else {
        throw HelperError.unavailable
    }
    let boxes = try runOCR(image: cropped, showText: options.showText)
    return [
        "status": "ok",
        "frame_hash": info.pixelHash,
        "backend": "vision",
        "boxes": boxes,
    ]
}

func captureFull(
    window: SCWindow,
    configuration: SCStreamConfiguration
) async throws -> (image: CGImage, info: FrameInfo) {
    let filter = SCContentFilter(desktopIndependentWindow: window)
    let image: CGImage
    do {
        image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration)
    } catch {
        throw HelperError.unavailable
    }
    guard let info = analyze(image, windowFrame: window.frame) else {
        throw HelperError.unavailable
    }
    return (image, info)
}

func runWatch(window: SCWindow, options: Options) async throws {
    // Cache the content filter and stream configuration for the whole watch loop.
    let filter = SCContentFilter(desktopIndependentWindow: window)
    let config = await makeConfiguration(for: window)
    var lastHash: String?
    let polls = max(1, options.maxPolls)
    for poll in 0..<polls {
        let image: CGImage
        do {
            image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        } catch {
            throw HelperError.unavailable
        }
        guard let info = analyze(image, windowFrame: window.frame) else {
            throw HelperError.unavailable
        }
        if info.pixelHash == lastHash {
            emit(["status": "unchanged", "frame_hash": info.pixelHash])
        } else {
            lastHash = info.pixelHash
            if options.ocr {
                emit(try ocrPayload(image: image, info: info, options: options))
            } else {
                emit(["status": "ok", "frame": frameDictionary(info)])
            }
        }
        if poll < polls - 1 && options.intervalMs > 0 {
            try await Task.sleep(nanoseconds: UInt64(options.intervalMs) * 1_000_000)
        }
    }
}

@main
struct SCKOcrProbe {
    static func main() async {
        do {
            let options = try parseOptions()
            if options.help {
                printUsage()
                return
            }
            if options.requestPermission {
                _ = CGRequestScreenCaptureAccess()
            }
            if options.checkPermission {
                emit(["screen_recording": CGPreflightScreenCaptureAccess()])
                return
            }
            guard CGPreflightScreenCaptureAccess() else {
                emit(["status": "permission_denied"])
                exit(2)
            }
            if options.listWindows {
                try await listWindows(options: options)
                return
            }
            let window = try await findWindow(options: options)
            if options.watch {
                try await runWatch(window: window, options: options)
                return
            }
            let config = makeConfiguration(for: window)
            let (image, info) = try await captureFull(window: window, configuration: config)
            if options.ocr {
                emit(try ocrPayload(image: image, info: info, options: options))
            } else if options.captureFrame {
                emit(["status": "ok", "frame": frameDictionary(info)])
            } else {
                emit(["status": "unavailable", "error": "invalid_args"])
                exit(64)
            }
        } catch let error as HelperError {
            emit(["status": error.rawValue])
            exit(2)
        } catch {
            emit(["status": "unavailable", "error": "helper_failed"])
            exit(1)
        }
    }
}
