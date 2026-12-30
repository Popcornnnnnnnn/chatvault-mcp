// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import AVFoundation
import AppKit
import SwiftUI

/// Offscreen checks run only against explicitly selected demo workspaces.
/// Never attach to another app, change system accessibility settings or approve a plan.
@MainActor
enum Verification {
    static func assertThat(_ ok: Bool, _ code: String) throws {
        if !ok { throw DeskFailure(code: code) }
    }
    /// Reject a uniform window, even when its backing PNG is large enough.
    static func hasContrast(_ image: CGImage) -> Bool {
        let width = 96
        let height = 64
        guard
            let gray = CGContext(
                data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: width,
                space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue),
            let pixels = gray.data
        else { return false }
        let rect = CGRect(x: 0, y: 0, width: width, height: height)
        gray.setFillColor(gray: 1, alpha: 1)
        gray.fill(rect)
        gray.interpolationQuality = .medium
        gray.draw(image, in: rect)
        return withExtendedLifetime(gray) {
            let bytes = UnsafeBufferPointer(start: pixels.assumingMemoryBound(to: UInt8.self), count: width * height)
            return Int(bytes.max() ?? 0) - Int(bytes.min() ?? 0) >= 24
        }
    }

    static func run(directory: URL) async throws {
        let info = try directory.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        try assertThat(info.isDirectory == true && info.isSymbolicLink != true, "invalid_output")
        let model = DeskModel()
        try await model.start()
        try assertThat(
            !model.profiles.isEmpty && model.profiles.allSatisfy { $0["synthetic"].bool }, "synthetic_profile_required")
        let commands = Commands(model)
        var frames = [String]()
        var checkedPlayers = [String]()
        var shortcuts = 0
        var maintenanceChecks = 0
        var lockPresses = 0
        var inputs = 0
        var actions = 0
        var guideFrames = [String]()
        var guideChecks = 0
        func capture(_ name: String, compact: Bool = false) async throws {
            let result = try await Offscreen.capture(model, directory: directory, name: name, compact: compact)
            inputs += result.inputs
            actions += result.actions
            if result.lockPressed { lockPresses += 1 }
            frames.append(name)
        }
        func proof(_ name: String) async throws {
            let result = try await Offscreen.capture(model, directory: directory, name: name, compact: false)
            inputs += result.inputs
            actions += result.actions
            if result.lockPressed { lockPresses += 1 }
            guideFrames.append(name)
        }
        let first = model.profiles[0]
        if model.profiles.count > 1 {
            model.languageOverride = true
            try await capture("accounts", compact: true)
        }
        var seen = Set<String>()
        for profile in model.profiles {
            try await model.choose(profile.id)
            try assertThat(
                model.profile == profile && model.data["account"] == profile["account"] && model.revealed == .null
                    && !model.modal, "crossed_selection")
            try assertThat(seen.insert(model.data["view_stamp"].string).inserted, "ambiguous_view")
            await model.checkAccess()
            try assertThat(!model.locked, model.error.isEmpty ? "lost_scope" : model.error)
            model.lock()
            try assertThat(model.data == .null && model.revealed == .null && !model.modal, "lock_failed")
        }
        try await model.choose(first.id)
        for zh in [true, false] {
            let lang = zh ? "zh" : "en"
            model.languageOverride = zh
            model.colorOverride = zh ? .light : .dark
            model.dismissGuide()
            model.switchSection(.rules)
            model.openGuide()
            try assertThat(
                model.demo && model.guideStep == .overview && model.section == .rules, "guide_overview_failed")
            try await proof(lang + "-guide-scope")
            model.guideAdvance()
            try assertThat(model.guideStep == .messages && model.section == .inbox, "guide_messages_failed")
            try await proof(lang + "-guide-messages")
            model.guideAdvance()
            try assertThat(
                model.guideStep == .rule && model.section == .rules && model.focusedRule == "launch",
                "guide_rule_failed")
            try await proof(lang + "-guide-rule")
            model.guideAdvance()
            try assertThat(model.guideStep == nil, "guide_finish_failed")
            model.openGuide()
            try assertThat(model.guideStep == .overview, "guide_reopen_failed")
            model.guideAdvance()
            model.guideBack()
            try assertThat(
                model.guideStep == .overview && model.section == .rules, "guide_back_failed")
            model.dismissGuide()
            try assertThat(model.guideStep == nil, "guide_dismiss_failed")
            guideChecks += 1
            let menu = commands.build("ChatVault MCP")
            try assertThat(
                model.startup["state"] != "blocked" && model.startup["state"] != .null
                    && model.maintenanceOptions["verification"].bool && !model.maintenanceOptions["can_check"].bool,
                "invalid_startup")
            try await model.loadMaintenance()
            model.servicePanel = true
            for tab in MaintenanceTab.allCases {
                model.serviceTab = tab
                try await capture(lang + "-maintenance-" + tab.rawValue, compact: !zh)
                maintenanceChecks += 1
            }
            model.closeMaintenance()
            guard let pages = menu.item(at: 2)?.submenu else { throw DeskFailure(code: "menu_unavailable") }
            for (index, page) in SectionID.allCases.enumerated() {
                guard let item = pages.item(at: index) else { throw DeskFailure(code: "shortcut_missing") }
                try assertThat(
                    item.title == page.name(zh) && !item.keyEquivalent.isEmpty && item.target === commands,
                    "unlabeled_shortcut")
                pages.performActionForItem(at: index)
                try assertThat(model.section == page, "shortcut_failed")
                shortcuts += 1
                try await capture(lang + "-" + page.id, compact: !zh)
                if page == .rules {
                    try assertThat(model.locked && model.data == .null, "failed_accessibility_press")
                    try await model.choose(first.id)
                    model.dismissGuide()
                    model.panel = .rule(model.selectedRow, model.recipe(model.selectedRow))
                    try await capture(lang + "-editor", compact: true)
                    model.panel = nil
                    if let row = model.rows.first {
                        let change: Value = [
                            "kind": "enable", "row": row["id"], "enabled": .flag(!row["enabled"].bool),
                        ]
                        let intent: Value = [
                            "key": .text(UUID().uuidString), "revision": model.data["revision"], "change": change,
                        ]
                        let preview = try await model.request("review", ["intent": intent])
                        try assertThat(
                            preview["plan"]["login"] == model.data["login"]
                                && preview["plan"]["actor"] == model.data["actor"], "wrong_review")
                        model.reviewing = preview
                        try await capture(lang + "-review")
                        pages.performActionForItem(at: index)
                        try assertThat(model.reviewing != nil, "confirmation_bypassed")
                        model.reviewing = nil
                    }
                }
            }
        }
        for area in ["chat", "moments"] {
            let item =
                area == "chat"
                ? model.data["inbox"].items.first { $0["kind"] == "video" && $0["text"] != .null }
                : model.data["stories"].items.first { $0["video"].bool }
            if let item {
                let data = try await model.request("video", ["area": .text(area), "record": item["id"]])
                let movie = try PreviewMovie(data, area: area)
                try assertThat(
                    movie.player.isMuted == model.skin["mute_" + area].bool && !movie.player.allowsExternalPlayback,
                    "wrong_mute_state")
                let asset = AVURLAsset(url: movie.file)
                let playable = try await asset.load(.isPlayable)
                let audio = try await asset.loadTracks(withMediaType: .audio)
                let generator = AVAssetImageGenerator(asset: asset)
                let (image, _) = try await generator.image(at: CMTime(value: 1, timescale: 1))
                try assertThat(playable && audio.isEmpty && image.width > 0 && image.height > 0, "unplayable_sample")
                checkedPlayers.append(area)
            }
        }
        let status = try await model.request("status")
        try assertThat(model.data["revision"] == status["revision"], "changed_configuration")
        let startupState = model.startup["state"]
        commands.lockView()
        try await capture("locked", compact: true)
        try assertThat(inputs > 0 && actions > 0 && lockPresses == 2, "missing_controls")
        let report: Value = [
            "profiles": .number(seen.count), "views": .strings(frames), "menu_checks": .number(shortcuts),
            "maintenance_views": .number(maintenanceChecks), "startup": startupState,
            "onboarding_views": .strings(guideFrames), "onboarding_checks": .number(guideChecks),
            "native_text_inputs": .number(inputs), "native_actions": .number(actions),
            "lock_accessibility_presses": .number(lockPresses),
            "external_dispatch": false, "native_verified": false, "voiceover_tested": false,
            "players": .strings(checkedPlayers), "confirmed": false, "offscreen": true,
        ]
        try writePrivate(Data(report.pretty.utf8), to: directory.appendingPathComponent("check.json"))
    }
}

@MainActor
private enum Offscreen {
    static func capture(_ model: DeskModel, directory: URL, name: String, compact: Bool) async throws -> (
        inputs: Int, actions: Int, lockPressed: Bool
    ) {
        let rect = NSRect(x: 0, y: 0, width: compact ? 1000 : 1120, height: compact ? 680 : 760)
        let window = NSWindow(contentRect: rect, styleMask: .borderless, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: model.theme == .dark ? .darkAqua : .aqua)
        let container = NSView(frame: NSRect(origin: .zero, size: rect.size))
        window.contentView = container
        let view = NSHostingView(rootView: DeskRoot(model: model))
        view.frame = container.bounds
        view.autoresizingMask = [.width, .height]
        container.addSubview(view)
        defer {
            window.contentView = nil
            window.close()
        }
        view.layoutSubtreeIfNeeded()
        window.displayIfNeeded()
        try await Task.sleep(nanoseconds: 90_000_000)
        view.layoutSubtreeIfNeeded()
        try Verification.assertThat(!window.isVisible && view.frame.size == rect.size, "unexpected_window")
        guard let rep = view.bitmapImageRepForCachingDisplay(in: rect) else {
            throw DeskFailure(code: "bitmap_unavailable")
        }
        view.cacheDisplay(in: rect, to: rep)
        guard let image = rep.cgImage, Verification.hasContrast(image) else {
            throw DeskFailure(code: "blank_view")
        }
        guard let png = rep.representation(using: .png, properties: [:]), png.count > 6000 else {
            throw DeskFailure(code: "empty_view")
        }
        try writePrivate(png, to: directory.appendingPathComponent(name + ".png"))
        var inputs = 0
        var actions = 0
        var lockButton: NSButton?
        func inspect(_ node: NSView) throws {
            guard !node.isHidden else { return }
            if let field = node as? NSTextField, field.isEditable, field.acceptsFirstResponder { inputs += 1 }
            if let button = node as? NSButton, let key = button.identifier?.rawValue, key.hasPrefix("desktop.icon.") {
                try Verification.assertThat(
                    button.accessibilityRole() == .button && !(button.accessibilityLabel() ?? "").isEmpty
                        && button.action != nil && button.image != nil, "unlabeled_icon")
                if key == "desktop.icon.lock" { lockButton = button }
                if button.isEnabled { actions += 1 }
            }
            for child in node.subviews { try inspect(child) }
        }
        try inspect(view)
        var pressed = false
        if name.hasSuffix("-rules") {
            guard let lockButton else { throw DeskFailure(code: "lock_button_missing") }
            try Verification.assertThat(
                lockButton.accessibilityLabel() == model.t("锁定视图", "Lock view"), "lock_label_missing")
            pressed = lockButton.accessibilityPerformPress()
            try Verification.assertThat(pressed, "inaccessible_lock")
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        return (inputs, actions, pressed)
    }
}
