// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct ReviewButton: View {
    @EnvironmentObject var m: DeskModel
    var disabled = false
    let action: () -> Void
    var body: some View {
        HStack {
            Spacer()
            Button(m.t("核对更改", "Review changes"), action: action)
                .buttonStyle(ActionStyle(primary: true)).disabled(disabled || m.busy)
        }.padding(.top, 4)
    }
}

struct Dialog<Content: View>: View {
    @EnvironmentObject var m: DeskModel
    let title: String
    let close: () -> Void
    @ViewBuilder let content: () -> Content
    @AccessibilityFocusState private var reading: Bool
    @State private var height: CGFloat = 680
    var body: some View {
        ZStack {
            Color.black.opacity(0.34).ignoresSafeArea()
            VStack(spacing: 0) {
                HStack {
                    Text(title).font(.system(size: 18, weight: .semibold))
                        .accessibilityAddTraits(.isHeader).accessibilityFocused($reading)
                    Spacer()
                    IconButton("xmark", m.t("关闭", "Close"), action: close)
                }.padding(.horizontal, 22).padding(.vertical, 15)
                DividerLine()
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) { content() }
                        .frame(maxWidth: .infinity, alignment: .leading).padding(24)
                        .background(
                            GeometryReader { proxy in
                                Color.clear.preference(key: ContentHeight.self, value: proxy.size.height)
                            })
                }
            }.frame(width: 612).frame(maxHeight: min(680, height + 62))
                .onPreferenceChange(ContentHeight.self) { height = $0 }
                .background(Ink.paper, in: RoundedRectangle(cornerRadius: 17))
                .clipShape(RoundedRectangle(cornerRadius: 17)).shadow(color: .black.opacity(0.2), radius: 24, y: 10)
                .padding(.vertical, 32)
                .accessibilityElement(children: .contain).accessibilityAddTraits(.isModal)
                .onAppear { reading = true }
        }.disabled(m.busy)
    }
}

private struct ContentHeight: PreferenceKey {
    static let defaultValue: CGFloat = 680
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
}

struct ConfirmationPanel: View {
    @EnvironmentObject var m: DeskModel
    let review: Value
    var plan: Value { review["plan"] }
    var change: Value { review["intent"]["change"] }
    var kind: String { plan["kind"].string }
    var deleting: Bool { kind == "clear" || kind == "remove" || plan["purge_count"].int > 0 }
    var body: some View {
        Dialog(title: m.t("确认更改", "Confirm change"), close: m.cancelReview) {
            HStack(spacing: 12) {
                Avatar(id: plan["actor"].string, size: 42)
                VStack(alignment: .leading, spacing: 4) {
                    Text(m.name(plan["actor"].string)).bold()
                    Text(
                        plan["actor"].string + " · " + plan["login"]["instance"].string
                            + " · \(plan["login"]["generation"].int)"
                    ).captionStyle()
                }
                Spacer()
                Chip(m.demo ? m.t("离线演示", "Offline demo") : m.t("仅本地", "Local only"), icon: "lock.fill")
            }
            DividerLine()
            RowTitle(m.label(kind))
            action
            if plan["affected_operations"].int > 0 {
                Text(
                    m.t(
                        "此更改会停止或清理 \(plan["affected_operations"].int) 个相关演练。",
                        "This stops or clears \(plan["affected_operations"].int) related rehearsals.")
                )
                .foregroundStyle(Ink.tone("amber"))
            }
            if plan["purge_count"].int > 0 {
                Text(
                    m.t(
                        "收窄范围会永久清理 \(plan["purge_count"].int) 条不再许可的记录及相关提醒。",
                        "Narrowing access removes \(plan["purge_count"].int) records and their alerts permanently.")
                )
                .foregroundStyle(Ink.tone("rose"))
            }
            if !plan["identities"].items.isEmpty {
                DisclosureGroup(m.t("核对身份", "Check identities") + " · \(plan["identities"].items.count)") {
                    ForEach(plan["identities"].items, id: \.id) { item in
                        HStack {
                            Text(item["display"].string)
                            Spacer()
                            Text(item.id).captionStyle()
                        }
                    }
                }
            }
            DisclosureGroup(m.t("查看完整更改", "Inspect exact changes")) {
                Text(change.pretty).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 8)
            }
            DividerLine()
            Text(m.t("仅更改此工作台。不会发送微信消息或执行交易。", "Changes stay in this workspace. No WeChat messages or transactions."))
                .captionStyle()
            HStack {
                Text(m.t("确认有效至 ", "Review by ") + m.date(review["expires_at"])).captionStyle()
                Spacer()
                Button(m.t("返回", "Back")) { m.reviewing = nil }.buttonStyle(ActionStyle())
                Button(deleting ? m.t("确认并清理", "Confirm removal") : m.t("确认", "Confirm")) {
                    m.confirm(review)
                }.buttonStyle(ActionStyle(primary: !deleting, danger: deleting))
            }
        }
    }

    @ViewBuilder private var action: some View {
        if plan["destination"] != .null {
            identity(m.t("来源", "Source"), plan["source_name"], plan["source"])
            identity(m.t("目标", "Destination"), plan["destination_name"], plan["destination"])
            Text(m.label(plan["representation"].string)).bold()
        } else if kind == "clear" {
            Text(
                m.label(change["collection"].string) + " · "
                    + m.t("永久清理 \(plan["count"].int) 条记录", "Permanently remove \(plan["count"].int) records")
            )
            .foregroundStyle(Ink.tone("rose"))
            if change["peer"] != .null { Text(m.name(change["peer"].string) + " · " + change["peer"].string) }
            if change["record"] != .null { Text(change["record"].string).captionStyle() }
            if change["all_epochs"].bool {
                Text(m.t("包括此账号之前的授权范围", "Includes earlier grants for this account")).bold()
            }
        } else if kind == "hide" || kind == "unhide" {
            if kind == "hide" {
                Text(m.t("隐藏 \(change["seconds"].int) 秒", "Hide for \(change["seconds"].int) seconds"))
            }
            Text(change["record"].string).captionStyle()
        } else if kind == "settings" || kind == "reset_appearance" {
            ForEach(plan["settings"].fields.keys.sorted(), id: \.self) { section in
                if plan["settings"][section] != m.config[section] {
                    let after = plan["settings"][section]
                    let keys = after.fields.keys.filter { after[$0] != m.config[section][$0] }.sorted()
                    Text(
                        m.label(section) + " · "
                            + keys.map { m.label($0 == "window" ? "window_hours" : $0) }.joined(separator: ", ")
                    )
                    .fixedSize(horizontal: false, vertical: true)
                    if section == "recalls" || section == "payments" {
                        Text(
                            after["enabled"].bool
                                ? m.t("启用本地保留", "Keep authorized local observations")
                                : m.t("停用本地保留", "Stop retaining local observations"))
                        if section == "recalls" && !after["mask"].bool && after["enabled"].bool {
                            Text(
                                m.t(
                                    "此账号的工作台可显示已授权的消息内容。",
                                    "This workspace can show the contents of authorized messages.")
                            ).foregroundStyle(Ink.tone("amber"))
                        }
                    }
                    if section == "appearance" {
                        Text(m.previewMenu(after)).font(.headline).slab(Ink.wash)
                    }
                }
            }
        } else {
            let book = plan["settings"]["book"]
            ForEach(Array(book["rows"].items.enumerated()), id: \.element.id) { i, row in
                let previous = m.rows.first { $0.id == row.id }
                let recipe = book["recipes"][row["recipe"].string]
                if kind == "reorder" || row != previous || recipe != m.recipe(row) {
                    HStack {
                        Text("\(i+1)").captionStyle()
                        VStack(alignment: .leading, spacing: 4) {
                            Text(recipe["title"].string).fontWeight(.medium)
                            Text(m.peerNames(row)).captionStyle()
                            if row["peers"].items.isEmpty {
                                Text(m.t("范围涵盖此类别今后获准的会话", "Includes future eligible chats in this category"))
                                    .captionStyle()
                            }
                        }
                        Spacer()
                        Chip(m.active(row["enabled"].bool), row["enabled"].bool ? "jade" : "slate")
                    }.slab(Ink.wash, padding: 10)
                    if row["enabled"].bool && kind != "reorder" {
                        DisclosureGroup(m.t("触发条件、回复与范围", "Triggers, replies and scope")) {
                            Text(
                                Value.object([
                                    "binding": row, "recipe": recipe, "schedule": plan["settings"]["schedule"],
                                ]).pretty
                            )
                            .font(.system(.caption, design: .monospaced)).frame(
                                maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
            }
            if kind == "remove", let row = m.rows.first(where: { $0["id"] == change["row"] }) {
                Text(m.title(row) + " · " + m.peerNames(row))
                Text(m.t("只能撤销最近一次移除。", "Only the most recent removal can be undone.")).captionStyle()
            }
            Text(
                m.t(
                    "启用 \(plan["active"].items.count) 条规则，按顺序命中第一条。",
                    "\(plan["active"].items.count) active. The first matching rule wins.")
            ).captionStyle()
        }
    }

    private func identity(_ label: String, _ name: Value, _ id: Value) -> some View {
        HStack {
            Text(label).captionStyle()
            Spacer()
            Text(name.string)
            Text(id.string).captionStyle()
        }
    }
}

extension DeskModel {
    func previewMenu(_ skin: Value) -> String {
        let names = [
            "prefix": skin["status_prefix"].string, "title": skin["menu_title"].string, "account": data["name"].string,
        ]
        return render(skin["menu_template"].string, with: names)
    }
}

// One pass only. A placeholder in a display name is literal text.
func render(_ template: String, with fields: [String: String]) -> String {
    var text = ""
    var remaining = template[...]
    while !remaining.isEmpty {
        if remaining.hasPrefix("{{") {
            text.append("{")
            remaining = remaining.dropFirst(2)
        } else if remaining.hasPrefix("}}") {
            text.append("}")
            remaining = remaining.dropFirst(2)
        } else if remaining.first == "{", let end = remaining.firstIndex(of: "}"),
            let value = fields[String(remaining[..<end].dropFirst())]
        {
            text += value
            remaining = remaining[remaining.index(after: end)...]
        } else {
            text.append(remaining.removeFirst())
        }
    }
    return text
}
