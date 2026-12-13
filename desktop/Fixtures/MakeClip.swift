// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

// Developer fixture generator. No media input, microphone or audio track.
// swiftc -parse-as-library MakeClip.swift -o make-clip && ./make-clip new.mp4
import AVFoundation
import CoreGraphics
import Foundation

@main
struct MakeClip {
    static let width = 384, height = 216
    enum Failure: Error { case render, encode }

    static func frame(_ number: Int) throws -> CVPixelBuffer {
        var buffer: CVPixelBuffer?
        guard CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_32BGRA, nil, &buffer) == kCVReturnSuccess,
            let buffer
        else { throw Failure.render }
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        guard
            let context = CGContext(
                data: CVPixelBufferGetBaseAddress(buffer), width: width, height: height,
                bitsPerComponent: 8, bytesPerRow: CVPixelBufferGetBytesPerRow(buffer),
                space: CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue)
        else { throw Failure.render }
        func color(_ red: CGFloat, _ green: CGFloat, _ blue: CGFloat) {
            context.setFillColor(red: red, green: green, blue: blue, alpha: 1)
        }
        color(0.07, 0.17, 0.22)
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))
        let phase = Double(number) * 2 * Double.pi / 60
        for i in 0..<18 {
            let angle = phase + 0.34 * Double(i)
            let length = 18 + 50 * (1 + cos(angle)) * 0.5
            color(0.17 + 0.19 * cos(angle + 0.3), 0.75 + 0.18 * cos(angle), 0.8)
            let bar = CGRect(x: 52 + 16 * Double(i), y: 108 - length, width: 9, height: 2 * length)
            context.addPath(CGPath(roundedRect: bar, cornerWidth: 4, cornerHeight: 4, transform: nil))
            context.fillPath()
        }
        return buffer
    }

    static func main() async throws {
        guard CommandLine.arguments.count == 2 else { throw Failure.encode }
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        guard !FileManager.default.fileExists(atPath: url.path) else { throw Failure.encode }
        let writer = try AVAssetWriter(outputURL: url, fileType: .mp4)
        let input = AVAssetWriterInput(
            mediaType: .video,
            outputSettings: [
                AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: width, AVVideoHeightKey: height,
                AVVideoCompressionPropertiesKey: [AVVideoAverageBitRateKey: 65_000],
            ])
        let source = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: nil)
        writer.add(input)
        guard writer.startWriting() else { throw Failure.encode }
        writer.startSession(atSourceTime: .zero)
        let deadline = Date().addingTimeInterval(20)
        for i in 0..<60 {
            while !input.isReadyForMoreMediaData {
                guard writer.status == .writing, Date() < deadline else { throw Failure.encode }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            let time = CMTime(value: Int64(i), timescale: 20)
            guard source.append(try frame(i), withPresentationTime: time) else { throw Failure.encode }
        }
        input.markAsFinished()
        await writer.finishWriting()
        guard writer.status == .completed else { throw Failure.encode }
    }
}
