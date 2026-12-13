// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

enum Ink {
    static func dynamic(_ light: Int, _ dark: Int) -> Color {
        Color(
            nsColor: NSColor(name: nil) { appearance in
                let value = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
                return NSColor(
                    srgbRed: CGFloat((value >> 16) & 255) / 255, green: CGFloat((value >> 8) & 255) / 255,
                    blue: CGFloat(value & 255) / 255, alpha: 1)
            })
    }
    static let paper = dynamic(0xFFFFFF, 0x202427)
    static let side = dynamic(0xF3F6F6, 0x181C1E)
    static let wash = dynamic(0xF7F9F9, 0x282D30)
    static let selected = dynamic(0xDDF3EB, 0x153D34)
    static let main = dynamic(0x17272A, 0xF0F5F4)
    static let muted = dynamic(0x526568, 0xB6C4C5)
    static let line = dynamic(0xDAE2E1, 0x40494A)
    static let accent = dynamic(0x006C53, 0x6CE3B9)
    static let solid = Color(red: 0.01, green: 0.43, blue: 0.33)
    static func tone(_ key: String) -> Color {
        switch key {
        case "blue", "image", "mention", "received": return dynamic(0x255DAB, 0x8EBAFF)
        case "violet", "link", "random", "voice": return dynamic(0x7151AE, 0xCBB0FF)
        case "amber", "file", "unknown", "queued": return dynamic(0x906000, 0xFFCA74)
        case "rose", "blocked", "packet", "ad": return dynamic(0xAE3D55, 0xFFA2B0)
        case "slate", "skipped", "expired", "retired": return muted
        default: return accent
        }
    }
}

struct ActionStyle: ButtonStyle {
    var primary = false
    var danger = false
    @Environment(\.isEnabled) private var enabled
    func makeBody(configuration: Configuration) -> some View {
        let fg = primary ? Color.white : (danger ? Ink.tone("rose") : Ink.main)
        let bg = primary ? (danger ? Color(red: 0.67, green: 0.18, blue: 0.27) : Ink.solid) : Ink.paper
        configuration.label.font(.system(size: 13, weight: .medium)).lineLimit(1)
            .foregroundStyle(fg).padding(.horizontal, 13).frame(minHeight: 32)
            .background(bg, in: RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(primary ? .clear : Ink.line, lineWidth: 1))
            .opacity(enabled ? (configuration.isPressed ? 0.62 : 1) : 0.45)
            .contentShape(Rectangle())
    }
}

struct IconButton: View {
    let icon: String
    let name: String
    let action: () -> Void
    init(_ icon: String, _ name: String, action: @escaping () -> Void) {
        self.icon = icon
        self.name = name
        self.action = action
    }
    var body: some View {
        AccessibleIcon(icon: icon, name: name, action: action).frame(width: 28, height: 28)
    }
}

// Keep icon-only actions keyboard reachable and named even without a visible title.
private struct AccessibleIcon: NSViewRepresentable {
    let icon: String
    let name: String
    let action: () -> Void
    final class Handler: NSObject {
        var call: (() -> Void)?
        @objc func invoke() { call?() }
    }
    final class ActionButton: NSButton {
        override func accessibilityPerformPress() -> Bool {
            guard isEnabled, !isHiddenOrHasHiddenAncestor, let action, let target else { return false }
            return sendAction(action, to: target)
        }
    }
    func makeCoordinator() -> Handler { Handler() }
    func makeNSView(context: Context) -> NSButton {
        let button = ActionButton()
        button.bezelStyle = .regularSquare
        button.isBordered = false
        button.imagePosition = .imageOnly
        button.target = context.coordinator
        button.action = #selector(Handler.invoke)
        button.setAccessibilityElement(true)
        button.setAccessibilityRole(.button)
        return button
    }
    func updateNSView(_ button: NSButton, context: Context) {
        context.coordinator.call = action
        button.isEnabled = context.environment.isEnabled
        button.identifier = NSUserInterfaceItemIdentifier("desktop.icon." + icon)
        button.image = NSImage(systemSymbolName: icon, accessibilityDescription: name)
        button.contentTintColor = NSColor(Ink.muted)
        button.toolTip = name
        button.setAccessibilityLabel(name)
        if icon == "xmark" {
            button.keyEquivalent = "\u{1b}"
            button.keyEquivalentModifierMask = []
        }
        if icon == "arrow.clockwise" {
            button.keyEquivalent = "r"
            button.keyEquivalentModifierMask = [.command]
        }
    }
}

struct Chip: View {
    let text: String
    var tone: String = "slate"
    var icon: String? = nil
    init(_ text: String, _ tone: String = "slate", icon: String? = nil) {
        self.text = text
        self.tone = tone
        self.icon = icon
    }
    var body: some View {
        let color = Ink.tone(tone)
        HStack(spacing: 4) {
            if let icon { Image(systemName: icon).accessibilityHidden(true) }
            Text(text).lineLimit(1)
        }.font(.system(size: 11, weight: .medium)).foregroundStyle(color)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .background(color.opacity(0.105), in: RoundedRectangle(cornerRadius: 6))
            .accessibilityElement(children: .combine)
    }
}

struct Glyph: View {
    var name: String
    var tone: String = "jade"
    var size: CGFloat = 34
    var body: some View {
        let color = Ink.tone(tone)
        Image(systemName: name).font(.system(size: size * 0.44, weight: .semibold))
            .frame(width: size, height: size).foregroundStyle(color)
            .background(color.opacity(0.11), in: RoundedRectangle(cornerRadius: size / 3.6))
            .accessibilityHidden(true)
    }
}

struct Avatar: View {
    @EnvironmentObject var model: DeskModel
    let id: String
    var size: CGFloat = 34
    var body: some View {
        let name = model.name(id)
        let radius: CGFloat =
            ["circle": size / 2, "rounded": size / 3.8, "square": 0][model.skin["avatar"].string] ?? 9
        let tone = ["jade", "blue", "amber", "violet", "rose"][id.utf8.reduce(0) { $0 + Int($1) } % 5]
        ZStack {
            RoundedRectangle(cornerRadius: radius).fill(Ink.tone(tone).opacity(0.13))
            if id.hasSuffix("@chatroom") {
                Image(systemName: "person.2.fill")
            } else {
                Text(name.isEmpty ? "?" : String(name.prefix(1)).uppercased())
            }
        }.foregroundStyle(Ink.tone(tone)).font(.system(size: size * 0.42, weight: .semibold))
            .frame(width: size, height: size).accessibilityHidden(true)
    }
}

struct Empty: View {
    let icon: String
    let title: String
    let hint: String
    init(_ icon: String, _ title: String, _ hint: String) {
        self.icon = icon
        self.title = title
        self.hint = hint
    }
    var body: some View {
        VStack(spacing: 12) {
            Glyph(name: icon, size: 54)
            Text(title).font(.title3.weight(.semibold))
            Text(hint).font(.body).foregroundStyle(Ink.muted).multilineTextAlignment(.center).frame(maxWidth: 380)
        }.padding(24).frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct RowTitle: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 13, weight: .semibold)).foregroundStyle(Ink.main)
            .frame(maxWidth: .infinity, alignment: .leading).accessibilityAddTraits(.isHeader)
    }
    init(_ text: String) { self.text = text }
}

struct DividerLine: View {
    var vertical = false
    var body: some View {
        if vertical { Ink.line.frame(width: 1) } else { Ink.line.frame(height: 1) }
    }
}

extension View {
    func slab(_ fill: Color = Ink.paper, padding: CGFloat = 14) -> some View {
        self.padding(padding).background(fill, in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(Ink.line, lineWidth: 1))
    }
    func captionStyle() -> some View { self.font(.system(size: 12)).foregroundStyle(Ink.muted) }
}

extension DeskModel {
    func trigger(_ name: String) -> String { name == "all" ? t("@所有人", "@everyone") : label(name) }
    func kindIcon(_ key: String) -> String {
        [
            "text": "text.bubble", "image": "photo", "voice": "waveform", "video": "video", "sticker": "face.smiling",
            "file": "doc.text", "link": "link", "tap": "hand.tap", "location": "mappin",
            "card": "person.text.rectangle",
            "packet": "envelope", "transfer": "arrow.left.arrow.right", "quote": "quote.bubble",
            "applet": "square.grid.2x2",
        ][key] ?? "doc"
    }
    func date(_ value: Value) -> String {
        guard value.int > 0 else { return "—" }
        let f = DateFormatter()
        f.locale = Locale(identifier: zh ? "zh_CN" : "en_US")
        f.timeZone = TimeZone(identifier: config["schedule"]["timezone"].string) ?? .current
        f.dateFormat = zh ? "M月d日 HH:mm" : "MMM d, HH:mm"
        return f.string(from: Date(timeIntervalSince1970: Double(value.int)))
    }
    func active(_ value: Bool) -> String { value ? t("已启用", "On") : t("已停用", "Off") }
    func shift(_ id: String, by: Int) {
        var ids = rows.map(\.id)
        guard let i = ids.firstIndex(of: id), ids.indices.contains(i + by) else { return }
        ids.swapAt(i, i + by)
        review(["kind": "reorder", "rows": .strings(ids)])
    }
}
