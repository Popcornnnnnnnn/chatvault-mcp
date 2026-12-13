// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct PreferencesPage: View {
    @EnvironmentObject var m: DeskModel
    @State var draft: Value
    @State private var section = "appearance"
    let sections = ["appearance", "schedule", "recalls", "payments", "departures"]
    var modified: [String] { sections.filter { draft[$0] != m.config[$0] } }
    var body: some View {
        VStack(spacing: 0) {
            Picker(m.t("设置类别", "Settings section"), selection: $section) {
                ForEach(sections, id: \.self) { key in
                    Text(m.label(key) + (modified.contains(key) ? " •" : "")).tag(key)
                }
            }.labelsHidden().pickerStyle(.segmented).padding(.horizontal, 24).padding(.vertical, 17)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    switch section {
                    case "appearance": AppearanceForm(skin: $draft.field("appearance"))
                    case "schedule": ScheduleForm(schedule: $draft.field("schedule"))
                    case "payments": PaymentForm(policy: $draft.field("payments"))
                    case "recalls": RecallForm(policy: $draft.field("recalls"))
                    default: DepartureForm(policy: $draft.field("departures"))
                    }
                }.frame(maxWidth: 720, alignment: .leading).padding(.horizontal, 20).padding(.bottom, 28)
                    .frame(maxWidth: .infinity)
            }.id(section)
            DividerLine()
            HStack {
                if section == "appearance" {
                    Button(m.label("reset_appearance")) { m.review(["kind": "reset_appearance"]) }
                        .buttonStyle(.link).disabled(!modified.isEmpty)
                }
                Spacer()
                if !modified.isEmpty {
                    Text(m.t("有未保存的更改", "Unsaved changes")).captionStyle()
                    Button(m.t("撤销更改", "Discard")) { draft = m.config }.buttonStyle(ActionStyle())
                }
                Button(m.t("核对更改", "Review changes")) {
                    var change: Value = ["kind": "settings"]
                    for key in modified { change[key] = draft[key] }
                    m.review(change)
                }.buttonStyle(ActionStyle(primary: true)).disabled(modified.isEmpty)
            }.padding(.horizontal, 24).padding(.vertical, 15).background(Ink.paper)
        }.background(Ink.wash)
            .onChange(of: draft["appearance"]) { m.draftAppearance = $0 }
    }
}

struct FormGroup<Content: View>: View {
    let label: String
    let icon: String
    @ViewBuilder let fields: () -> Content
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label(label, systemImage: icon).font(.system(size: 14, weight: .semibold))
                .foregroundStyle(Ink.accent).accessibilityAddTraits(.isHeader)
            fields()
        }.frame(maxWidth: .infinity, alignment: .leading).slab(Ink.paper, padding: 18)
    }
}

struct Field: View {
    let label: String
    @Binding var value: Value
    var body: some View {
        HStack {
            Text(label).frame(width: 158, alignment: .leading)
            TextField(label, text: $value.text).textFieldStyle(.roundedBorder)
        }
    }
}

private struct AppearanceForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var skin: Value
    let tones = ["jade", "blue", "violet", "amber", "rose", "slate"]
    var body: some View {
        FormGroup(label: m.t("外观预览", "Appearance preview"), icon: "paintpalette") {
            HStack(spacing: 22) {
                Choice(m.t("语言", "Language"), $skin.field("language"), ["system", "zh", "en"])
                Choice(m.t("主题", "Theme"), $skin.field("theme"), ["system", "light", "dark"])
            }
            HStack(spacing: 12) {
                Avatar(id: m.data["actor"].string, size: 38)
                VStack(alignment: .leading, spacing: 3) {
                    Text(m.previewMenu(skin)).font(.system(size: 15, weight: .semibold)).lineLimit(2)
                    let peer = m.destinations.first?.id ?? ""
                    Text(
                        render(
                            skin["sender_template"].string,
                            with: ["sender": m.data["name"].string, "peer": m.name(peer)])
                    )
                    .captionStyle().lineLimit(2)
                }
                Spacer()
                if skin["timestamps"].bool { Text(m.date(.number(Int(Date().timeIntervalSince1970)))).captionStyle() }
                if skin["badges"].bool {
                    ForEach(["owner", "admin"], id: \.self) { key in Chip(m.label(key), skin[key].string) }
                }
            }.slab(Ink.wash, padding: 12)
            Field(label: m.t("菜单标题", "Menu title"), value: $skin.field("menu_title"))
            Field(label: m.t("状态前缀", "Status prefix"), value: $skin.field("status_prefix"))
            Field(label: m.t("菜单模板", "Menu template"), value: $skin.field("menu_template"))
            Text(m.t("保留 {title}，可添加 {prefix} 和 {account}。", "Keep {title}. Add {prefix} and {account} if useful."))
                .captionStyle()
            Field(label: m.t("发送者模板", "Sender template"), value: $skin.field("sender_template"))
            Text(m.t("保留 {sender}，可添加 {peer}。", "Keep {sender}. Add {peer} for the chat.")).captionStyle()
        }
        FormGroup(label: m.t("消息和群成员", "Messages and groups"), icon: "person.2") {
            HStack(spacing: 20) {
                Choice(m.t("头像", "Avatar"), $skin.field("avatar"), ["rounded", "circle", "square"])
                Choice(m.t("置顶位置", "Pinned chats"), $skin.field("pins"), ["top", "bottom", "inline"])
                Toggle(m.t("显示时间", "Timestamps"), isOn: $skin.field("timestamps").enabled)
            }
            People(label: m.t("置顶会话", "Pin chats"), values: $skin.field("pinned"), choices: m.contacts)
            HStack(spacing: 20) {
                Toggle(m.t("显示徽章", "Badges"), isOn: $skin.field("badges").enabled)
                Choice(m.label("owner"), $skin.field("owner"), tones)
                Choice(m.label("admin"), $skin.field("admin"), tones)
            }
            HStack(spacing: 20) {
                Choice(m.t("撤回徽章", "Recall badge"), $skin.field("recall_color"), tones)
                Toggle(m.t("显示提示", "Show hints"), isOn: $skin.field("hints").enabled)
            }
        }
        FormGroup(label: m.t("发现与媒体", "Discover and media"), icon: "rectangle.grid.2x2") {
            Options(values: $skin.field("navigation"), options: ["search", "games", "channels", "programs"])
            DividerLine()
            HStack(spacing: 22) {
                Toggle(m.t("隐藏广告", "Hide ads"), isOn: $skin.field("hide_ads").enabled)
                Toggle(m.t("隐藏企业内容", "Hide enterprise posts"), isOn: $skin.field("hide_enterprise").enabled)
            }
            Text(
                m.t(
                    "仅筛选明确标记的动态。未分类的内容始终保留。",
                    "Filters only explicitly labeled posts. Unclassified posts remain visible.")
            ).captionStyle()
            HStack(spacing: 22) {
                Toggle(m.t("聊天视频默认静音", "Mute chat videos"), isOn: $skin.field("mute_chat").enabled)
                Toggle(m.t("朋友圈视频默认静音", "Mute Moments videos"), isOn: $skin.field("mute_moments").enabled)
            }
        }
    }
}

struct Overrides<Content: View>: View {
    @EnvironmentObject var m: DeskModel
    @Binding var values: Value
    let initial: Value
    @State private var selected: Value = ""
    @ViewBuilder let editor: (Binding<Value>) -> Content
    var body: some View {
        ForEach(values.fields.keys.sorted(), id: \.self) { key in
            DisclosureGroup(m.name(key) + " · " + key) {
                VStack(alignment: .leading, spacing: 12) {
                    editor($values.field(key))
                    Button(m.t("移除此会话设置", "Remove chat override")) { values.remove(key) }.buttonStyle(
                        ActionStyle(danger: true))
                }.padding(.top, 8).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        HStack {
            PersonChoice(
                title: m.t("会话", "Chat"), selected: $selected,
                choices: m.contacts.filter { $0["joined"].bool && values[$0.id] == .null })
            Button(m.t("新增单独设置", "Add override")) {
                values[selected.string] = initial
                selected = ""
            }.buttonStyle(ActionStyle()).disabled(selected.string.isEmpty)
        }
    }
}

private struct ScheduleForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var schedule: Value
    var body: some View {
        FormGroup(label: m.t("账号默认值", "Account defaults"), icon: "clock") {
            Field(label: m.t("时区", "Time zone"), value: $schedule.field("timezone"))
            TimingFields(config: $schedule, defaults: true)
            People(
                label: m.t("优先排除的会话或成员", "Exclude chats or senders first"), values: $schedule.field("exclude"),
                choices: m.contacts)
            Text(
                m.t(
                    "时段外直接跳过。会话设置优先于规则的延迟和间隔，最后使用账号默认值。",
                    "Outside active hours the event is skipped. Chat timing takes precedence over rule timing, then account defaults."
                )
            ).captionStyle()
        }
        FormGroup(label: m.t("单独设置会话", "Chat overrides"), icon: "bubble.left.and.bubble.right") {
            Overrides(values: $schedule.field("peers"), initial: ["enabled": true]) { peer in
                Toggle(m.t("允许匹配", "Allow matching"), isOn: peer.field("enabled").enabled)
                TimingFields(config: peer, peer: true)
            }
        }
    }
}
