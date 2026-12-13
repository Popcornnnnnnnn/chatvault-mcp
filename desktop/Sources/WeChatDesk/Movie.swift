// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import AVKit
import CryptoKit
import SwiftUI

// The desktop cannot play an arbitrary file or URL. Both sides verify the fixture.
final class PreviewMovie {
    private static let digest = "286fa2a590c3f152f82352062db8d733c92ad0e7230c155219d19dfb5d264c41"
    let player: AVPlayer
    let area: String
    let file: URL

    init(_ result: Value, area: String) throws {
        guard ["chat", "moments"].contains(area), result["area"].string == area, result["synthetic"].bool,
            case .flag(let muted) = result["muted"], let bytes = Data(base64Encoded: result["base64"].string),
            SHA256.hash(data: bytes).map({ String(format: "%02x", $0) }).joined() == Self.digest
        else { throw DeskFailure(code: "preview_unavailable") }
        self.area = area
        file = FileManager.default.temporaryDirectory.appendingPathComponent("desk-" + UUID().uuidString + ".mp4")
        try writePrivate(bytes, to: file)
        player = AVPlayer(url: file)
        player.isMuted = muted
        player.allowsExternalPlayback = false
        player.preventsDisplaySleepDuringVideoPlayback = false
    }
    deinit {
        player.pause()
        try? FileManager.default.removeItem(at: file)
    }
}

struct VideoButton: View {
    @EnvironmentObject var m: DeskModel
    let area: String
    let id: String
    var body: some View {
        Button {
            m.run {
                let response = try await m.request("video", ["area": .text(area), "record": .text(id)])
                m.panel = .movie(try PreviewMovie(response, area: area))
            }
        } label: {
            Label(m.t("查看视频", "View video"), systemImage: "play.rectangle")
        }.buttonStyle(.link)
    }
}

struct MoviePanel: View {
    @EnvironmentObject var m: DeskModel
    let movie: PreviewMovie
    var body: some View {
        VideoPlayer(player: movie.player).frame(height: 318)
            .accessibilityLabel(m.t("本地视频", "Local video")).onDisappear { movie.player.pause() }
        Text(
            m.t(
                "这是三秒无声样片。播放器载入时采用当前区域的静音偏好。",
                "This three-second clip is silent. The player starts with this view’s mute preference.")
        ).captionStyle()
    }
}
