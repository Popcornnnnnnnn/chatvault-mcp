// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

private let kinds = [
    "text", "image", "voice", "sticker", "video", "location", "card", "applet", "tap", "music",
    "file", "bundle", "quote", "link", "channel", "unknown",
]

private struct ScopeForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var policy: Value
    let title: String
    var body: some View {
        FormGroup(label: title, icon: "checkmark.shield") {
            HStack(spacing: 22) {
                Toggle(m.t("允许保留", "Allow retention"), isOn: $policy.field("enabled").enabled)
                Toggle(m.label("dm"), isOn: $policy.field("direct").enabled)
                Toggle(m.label("group"), isOn: $policy.field("groups").enabled)
            }
            People(
                label: m.t("仅以下会话（空选为全部）", "Only these chats (empty includes all)"), values: $policy.field("allow"),
                choices: m.contacts)
            People(
                label: m.t("排除会话或成员", "Exclude chats or senders"), values: $policy.field("deny"), choices: m.contacts)
            Text(
                m.t(
                    "排除项优先。缩小范围时，确认页会列出将被清理的记录数。",
                    "Exclusions take priority. Before saving a narrower scope, review how many records it removes.")
            ).captionStyle()
        }
    }
}

struct RecallForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var policy: Value
    var body: some View {
        ScopeForm(policy: $policy, title: m.t("本地消息与撤回证据", "Local messages and recall evidence"))
        FormGroup(label: m.t("保留类型与显示", "Retention and display"), icon: "archivebox") {
            HStack(spacing: 22) {
                Toggle(m.t("自己的消息", "My messages"), isOn: $policy.field("own").enabled)
                Toggle(m.t("其他人的消息", "Others’ messages"), isOn: $policy.field("others").enabled)
                Toggle(m.t("遮盖内容", "Mask content"), isOn: $policy.field("mask").enabled)
            }
            DividerLine()
            Options(values: $policy.field("kinds"), options: kinds)
            DividerLine()
            Toggle(m.t("显示撤回提醒", "Show recall alerts"), isOn: $policy.field("notify").enabled)
            Field(label: m.t("本地提醒模板", "Local alert template"), value: $policy.field("notice"))
            Text("{sender}  ·  {peer}  ·  {kind}").captionStyle()
        }
        if m.demo {
            FormGroup(label: m.t("转发演练授权", "Forwarding rehearsal permissions"), icon: "arrowshape.turn.up.right") {
                Text(
                    m.t(
                        "每条授权绑定来源、目标和类型。每次转发仍需单独确认。",
                        "Each permission covers one source, one destination and selected types. Each rehearsal still requires confirmation."
                    )
                ).captionStyle()
                let grants = $policy.field("forwards")
                ForEach(grants.wrappedValue.items.indices, id: \.self) { i in
                    let grant = grants.item(i)
                    VStack(alignment: .leading, spacing: 12) {
                        PersonChoice(
                            title: m.t("来源", "Source"), selected: grant.field("source"),
                            choices: m.contacts.filter { $0["joined"].bool })
                        PersonChoice(
                            title: m.t("目标", "Destination"), selected: grant.field("destination"),
                            choices: m.destinations)
                        Options(values: grant.field("kinds"), options: kinds.filter { $0 != "unknown" })
                        Button(m.t("移除授权", "Remove permission")) { grants.wrappedValue.delete(i) }.buttonStyle(
                            ActionStyle(danger: true))
                    }.slab(Ink.wash)
                }
                Button(m.t("添加授权", "Add permission")) {
                    grants.wrappedValue.add(["source": "", "destination": "", "kinds": []])
                }.buttonStyle(ActionStyle()).disabled(grants.wrappedValue.items.count >= 32)
            }
        }
    }
}

struct DepartureForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var policy: Value
    var body: some View {
        FormGroup(label: m.t("成员离开群聊", "Members leaving a group"), icon: "person.badge.minus") {
            Toggle(m.t("显示本地离群提醒", "Show local departure alerts"), isOn: $policy.field("enabled").enabled)
            Text(
                m.t(
                    "在群成员页手动核对。只比较相邻的完整名单。更改此设置会重建基线。",
                    "Compare in Groups. Only consecutive complete rosters qualify. Changes here reset the baseline.")
            ).captionStyle()
            Field(label: m.t("本地提醒模板", "Local alert template"), value: $policy.field("notice"))
            Text("{sender}  ·  {peer}").captionStyle()
            People(
                label: m.t("排除群聊或成员", "Exclude groups or members"), values: $policy.field("exclude"),
                choices: m.contacts)
        }
    }
}

private struct Pause: View {
    @EnvironmentObject var m: DeskModel
    @Binding var time: Value
    var body: some View {
        let now = Int(Date().timeIntervalSince1970)
        HStack {
            Toggle(
                m.t("暂停至", "Pause until"),
                isOn: Binding(get: { time.int > 0 }, set: { time = .number($0 ? now + 3600 : 0) }))
            if time.int > 0 {
                DatePicker(
                    m.t("暂停截止", "Pause end"),
                    selection: Binding(
                        get: { Date(timeIntervalSince1970: Double(time.int)) },
                        set: { time = .number(Int($0.timeIntervalSince1970)) })
                ).labelsHidden().datePickerStyle(.field)
                if time.int <= now { Chip(m.t("已结束", "Ended")) }
            }
        }
    }
}

private struct PaymentOptions: View {
    @EnvironmentObject var m: DeskModel
    @Binding var settings: Value
    var body: some View {
        Toggle(m.t("保留此范围的记录与提醒", "Keep records and alerts for this scope"), isOn: $settings.field("enabled").enabled)
        Field(label: m.t("标题", "Title"), value: $settings.field("title"))
        Field(label: m.t("模板", "Template"), value: $settings.field("body"))
        Text("{kind}  ·  {outcome}  ·  {peer}  ·  {sender}").captionStyle()
        Pause(time: $settings.field("pause_until"))
        WindowFields(label: m.t("设置静音时段", "Set quiet hours"), window: $settings.field("quiet"))
        if m.demo {
            Toggle(
                m.t("允许无金额提醒的转发演练", "Allow rehearsing amount-free alerts"),
                isOn: $settings.field("destination").optional(""))
            if settings["destination"] != .null {
                PersonChoice(
                    title: m.t("授权目标", "Permitted target"), selected: $settings.field("destination"),
                    choices: m.destinations)
            }
        }
    }
}

struct PaymentForm: View {
    @EnvironmentObject var m: DeskModel
    @Binding var policy: Value
    var body: some View {
        ScopeForm(policy: $policy, title: m.t("收款信号", "Payment observations"))
        FormGroup(label: m.t("提醒范围", "Alert scope"), icon: "bell.badge") {
            Options(values: $policy.field("kinds"), options: ["packet", "transfer"])
            Pause(time: $policy.field("pause_until"))
            Text(
                m.t(
                    "这里的暂停适用于整个账号。静音期间仍保留已授权的本地记录。",
                    "This pause covers the entire account. Quiet periods still allow authorized local records.")
            ).captionStyle()
        }
        FormGroup(label: m.t("默认提醒", "Default alerts"), icon: "bell") {
            PaymentOptions(settings: $policy.field("default"))
        }
        FormGroup(label: m.t("按会话类别", "Chat categories"), icon: "rectangle.3.group") {
            ForEach(["dm", "group"], id: \.self) { type in
                Toggle(
                    m.t("单独设置", "Override") + " · " + m.label(type),
                    isOn: $policy.field(type).optional(policy["default"]))
                if policy[type] != .null {
                    VStack(alignment: .leading, spacing: 12) {
                        PaymentOptions(settings: $policy.field(type))
                    }.slab(Ink.wash)
                }
            }
        }
        FormGroup(label: m.t("按指定会话", "Individual chats"), icon: "person") {
            Text(m.t("单独设置会话后，此处替代类别或默认提醒设置。", "A chat override replaces the category or default alert preferences."))
                .captionStyle()
            Overrides(values: $policy.field("overrides"), initial: policy["default"]) { settings in
                PaymentOptions(settings: settings)
            }
        }
    }
}
