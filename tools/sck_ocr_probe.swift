// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Capture only an on-screen WeChat window. Never raise it or read window titles.
// Redacted OCR uses per-process tokens so equal-length changes remain detectable.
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
    case windowNotFound = "window_not_found"
    case unavailable = "unavailable"
}

struct Options {
    var help = false
    var checkPermission = false
    var requestPermission = false
    var listWindows = false
    var captureFrame = false
    var ocr = false
    var watch = false
    var showText = false
    var windowID: UInt32?
    var viewport: (left: Double, top: Double, right: Double, bottom: Double) = defaultViewport
    var intervalMs = 2000
    var maxPolls = 1
}

struct FrameInfo {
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
    do {
        try FileHandle.standardOutput.write(contentsOf: line)
    } catch {
        exit(1)
    }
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
      --viewport l,t,r,b          Normalized crop, default \(defaultViewport.left),\(defaultViewport.top),\(defaultViewport.right),\(defaultViewport.bottom)
      --show-text                 Emit OCR text (default redacts it)
      --interval-ms <ms>          Watch poll interval, default 2000
      --max-polls <n>             Watch poll count, default 1 (0 runs until interrupted)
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
            continue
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
            guard index < args.count, args[index] == defaultBundleID else { throw HelperError.invalidArgs }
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
            guard index < args.count, let value = Int(args[index]), (100...3600000).contains(value) else { throw HelperError.invalidArgs }
            options.intervalMs = value
        case "--max-polls":
            index += 1
            guard index < args.count, let value = Int(args[index]), value >= 0 else { throw HelperError.invalidArgs }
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
    return image.cropping(to: rect)
}

func sampleBackground(rgba: [UInt8], width: Int, height: Int, box: CGRect) -> (Int, Int, Int) {
    let minX = min(width - 1, max(0, Int((box.minX * Double(width)).rounded())))
    let maxX = max(minX, min(width - 1, Int((box.maxX * Double(width)).rounded())))
    let minY = min(height - 1, max(0, Int((box.minY * Double(height)).rounded())))
    let maxY = max(minY, min(height - 1, Int((box.maxY * Double(height)).rounded())))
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

private let redactionKey = SymmetricKey(size: .bits256)

func runOCR(image: CGImage, showText: Bool) throws -> [[String: Any]] {
    guard let rgba = rgbaBuffer(from: image) else { throw HelperError.unavailable }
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
        let textOut: String
        if showText {
            textOut = trimmed
        } else {
            let normalized = trimmed.precomposedStringWithCompatibilityMapping.lowercased()
            let token = HMAC<SHA256>.authenticationCode(for: Data(normalized.utf8), using: redactionKey)
            textOut = Data(token).base64EncodedString()
        }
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

func matchingWindows() async throws -> [SCWindow] {
    let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
    return content.windows.filter {
        $0.owningApplication?.bundleIdentifier == defaultBundleID &&
        $0.isOnScreen && $0.windowLayer == 0 &&
        $0.frame.width > 0 && $0.frame.height > 0
    }.sorted {
        let a = $0.frame.width * $0.frame.height
        let b = $1.frame.width * $1.frame.height
        return a == b ? $0.windowID < $1.windowID : a > b
    }
}

@MainActor
func runWatch(options: Options) async throws {
    var pinned = options.windowID
    var lastHash: String?
    var filter: SCContentFilter?
    var config: SCStreamConfiguration?
    var size: CGSize?
    var poll = 0
    while options.maxPolls == 0 || poll < options.maxPolls {
        if poll > 0 {
            try await Task.sleep(nanoseconds: UInt64(options.intervalMs) * 1_000_000)
        }
        poll += 1
        // Refresh visibility and geometry, never follow another window after close/minimize.
        let windows = try await matchingWindows()
        guard let window = windows.first(where: { pinned == nil || $0.windowID == pinned }) else {
            throw HelperError.windowNotFound
        }
        pinned = window.windowID
        // Metadata-only probes report geometry to FrameGate without recognizing text.
        if options.ocr && (window.frame.width < 200 || window.frame.height < 240) {
            emit(["status": "minimized_or_too_small"])
            continue
        }
        if size != window.frame.size {
            // Resolve NSScreen on the main actor before creating the filter (CGS initialization).
            config = makeConfiguration(for: window)
            filter = SCContentFilter(desktopIndependentWindow: window)
            size = window.frame.size
        }
        guard let filter, let config else { throw HelperError.unavailable }
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        // Gate and recognize the same crop. Changes in the sidebar never trigger OCR.
        guard let pane = options.ocr ? cropViewport(image, viewport: options.viewport) : image,
              let info = analyze(pane, windowFrame: window.frame) else {
            throw HelperError.unavailable
        }
        if options.ocr && info.blackRatio >= 0.98 {
            emit(["status": "black_screen"])
        } else if info.pixelHash == lastHash {
            emit(["status": "unchanged"])
        } else if options.ocr {
            let boxes = try runOCR(image: pane, showText: options.showText)
            emit(["status": "ok", "backend": "vision", "boxes": boxes])
            lastHash = boxes.isEmpty ? nil : info.pixelHash
        } else {
            emit(["status": "ok", "frame": frameDictionary(info)])
            lastHash = info.pixelHash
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
                let windows: [[String: Any]] = try await matchingWindows().map {
                    ["window_id": Int($0.windowID), "width_pt": Double($0.frame.width),
                     "height_pt": Double($0.frame.height)]
                }
                emit(["status": "ok", "windows": windows])
                return
            }
            guard options.watch || options.ocr || options.captureFrame else {
                throw HelperError.invalidArgs
            }
            var capture = options
            if !capture.watch { capture.maxPolls = 1 }
            try await runWatch(options: capture)
        } catch let error as HelperError {
            emit(["status": error.rawValue])
            exit(2)
        } catch {
            emit(["status": CGPreflightScreenCaptureAccess() ? "unavailable" : "permission_denied"])
            exit(1)
        }
    }
}
