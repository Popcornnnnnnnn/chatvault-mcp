// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct PanelLayer: View {
    @EnvironmentObject var m: DeskModel
    let panel: Panel
    var body: some View {
        Dialog(title: title, close: m.dismissPanel) {
            switch panel {
            case .movie(let movie): MoviePanel(movie: movie)
            case .profiles: ProfilesPage().frame(maxWidth: .infinity)
            case .rule(let row, let recipe): RuleEditor(row, recipe)
            case .assign(let row): AssignmentEditor(row: row)
            case .copy(let row, let kind): CopyEditor(row: row, kind: kind)
            case .relay(let record, let kind): RelayEditor(item: record, kind: kind)
            case .profile(let person): ProfileDetails(person: person)
            case .navigation(let key): LocalSearch(area: key)
            case .receipt(let operation): ReceiptDetails(op: operation)
            }
        }
    }
    var title: String {
        switch panel {
        case .movie(let movie):
            return m.t("本地视频演示", "Local video sample") + " · "
                + (movie.area == "chat" ? m.t("消息", "Messages") : m.t("朋友圈", "Moments"))
        case .profiles: return m.t("切换账号", "Switch workspace")
        case .rule(let row, _): return m.label(row == .null ? "create" : "edit")
        case .assign: return m.label("assign")
        case .copy(_, let kind), .relay(_, let kind), .navigation(let kind): return m.label(kind)
        case .receipt: return m.t("演练回执", "Rehearsal receipt")
        case .profile: return m.t("本地资料", "Local profile")
        }
    }
}

private struct ProfileDetails: View {
    @EnvironmentObject var m: DeskModel
    let person: Value
    var body: some View {
        HStack(spacing: 14) {
            Avatar(id: person.id, size: 54)
            VStack(alignment: .leading, spacing: 6) {
                Text(person["display"].string.isEmpty ? person.id : person["display"].string)
                    .font(.title3.bold()).fixedSize(horizontal: false, vertical: true)
                Text(person.id).captionStyle().textSelection(.enabled)
            }
            Spacer()
            Chip(m.label(person["kind"].string), "blue")
        }
        DividerLine()
        Text(m.t("仅显示当前账号可查看的本地资料。", "Only profile details available to this local account appear here."))
            .captionStyle()
    }
}

private struct LocalSearch: View {
    @EnvironmentObject var m: DeskModel
    let area: String
    @State private var query = ""
    var found: [Value] {
        m.data["inbox"].items.filter { item in
            let body = item["text"].string
            if area == "programs" && item["kind"] != "applet" { return false }
            if area == "channels" && item["kind"] != "channel" { return false }
            if area == "games"
                && (item["kind"] != "applet" || !(body.contains("游戏") || body.localizedCaseInsensitiveContains("game")))
            {
                return false
            }
            return matches([m.name(item["peer"].string), item["display"].string, body, m.label(item["kind"].string)])
        }
    }
    func matches(_ values: [String]) -> Bool {
        query.isEmpty || values.contains { $0.localizedCaseInsensitiveContains(query) }
    }
    var body: some View {
        TextField(m.t("搜索本地可见内容", "Search visible local items"), text: $query).textFieldStyle(.roundedBorder)
            .controlSize(.large)
        Text(
            area == "games"
                ? m.t("仅筛选本地标题含“游戏”或 game 的小程序。", "Only local mini program titles containing 游戏 or game are included.")
                : m.t("仅在当前列表内搜索，已遮盖的内容不参与搜索。", "Searches the current lists. Masked text stays out of search.")
        ).captionStyle()
        if area == "search" {
            ForEach(m.contacts.filter { matches([$0.id, m.name($0.id)]) }, id: \.id) { item in
                Button {
                    m.showProfile(item.id)
                } label: {
                    HStack {
                        Avatar(id: item.id)
                        Text(m.name(item.id))
                        Spacer()
                        Text(item.id).captionStyle()
                    }
                    .contentShape(Rectangle())
                }.buttonStyle(.plain)
            }
        }
        RowTitle(m.t("本地消息", "Local messages") + " · \(found.count)")
        ForEach(found, id: \.id) { item in
            HStack {
                Glyph(name: m.kindIcon(item["kind"].string))
                Text(item["display"].string)
                Text(item["text"].string.isEmpty ? m.label(item["kind"].string) : item["text"].string)
                    .captionStyle().lineLimit(2)
            }
        }
    }
}

extension DeskModel {
    func paymentOptions(_ peer: String) -> Value {
        let policy = config["payments"]
        let direct = policy["overrides"][peer]
        let category = policy[peer.hasSuffix("@chatroom") ? "group" : "dm"]
        return direct != .null ? direct : (category != .null ? category : policy["default"])
    }
    func relayChoices(_ item: Value, kind: String) -> [Value] {
        let peer = item["peer"].string
        let available = destinations.filter { $0.id != peer }
        switch kind {
        case "repeat": return destinations.filter { $0.id == peer }
        case "forward_recall":
            return available.filter { p in
                config["recalls"]["forwards"].items.contains {
                    $0["source"] == item["peer"] && $0["destination"] == p["id"]
                        && $0["kinds"].items.contains(item["kind"])
                }
            }
        case "forward_payment": return available.filter { $0["id"] == paymentOptions(peer)["destination"] }
        default: return available
        }
    }
}

private struct RelayEditor: View {
    @EnvironmentObject var m: DeskModel
    let item: Value
    let kind: String
    @State private var choice: Value = ""
    var body: some View {
        let source = item["peer"].string
        let options = m.relayChoices(item, kind: kind)
        let representation: Value = kind == "forward_payment" ? "payment_notice" : item["kind"]
        let destination = kind == "repeat" ? item["peer"] : choice
        Text(m.t("仅演练一个本地操作，需在回执中逐段推进。", "Queue a local rehearsal only. Advance each part from its receipt."))
            .captionStyle()
        RowTitle(m.t("来源", "Source"))
        Text(m.name(source) + " · " + source)
        RowTitle(m.t("保留的形式", "Representation"))
        Chip(m.label(representation.string), "blue", icon: m.kindIcon(representation.string))
        RowTitle(m.t("目标", "Destination"))
        if options.isEmpty {
            Text(m.t("没有获准的目标。请检查设置中的转发范围。", "No eligible target. Check forwarding permissions in Settings."))
                .captionStyle()
        } else if kind == "repeat" {
            Text(m.name(source) + " · " + source)
        } else {
            PersonChoice(title: m.t("会话", "Chat"), selected: $choice, choices: options)
        }
        ReviewButton(disabled: !options.contains { $0["id"] == destination }) {
            m.review([
                "kind": .text(kind), "source": item["peer"], "record": item["id"], "destination": destination,
                "representation": representation,
            ])
        }
    }
}

private struct ReceiptDetails: View {
    @EnvironmentObject var m: DeskModel
    let op: Value
    var body: some View {
        HStack {
            RowTitle(m.label(op["action"].string))
            Chip(m.label(op["state"].string), op["state"].string)
        }
        Text(m.name(op["destination"].string) + " · " + op["destination"].string)
        Text(op["operation_id"].string).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
        Text(m.t("计划时间", "Scheduled") + " · " + m.date(op["due_at"]) + " · " + m.label(op["reason"].string))
            .captionStyle()
        ForEach(Array(op["parts"].items.enumerated()), id: \.offset) { _, part in
            HStack {
                Glyph(name: m.kindIcon(part["kind"].string))
                Text("\(part["position"].int+1) · " + m.label(part["kind"].string))
                Spacer()
                Chip(m.label(part["state"].string), part["state"].string)
            }.slab(Ink.wash, padding: 10)
        }
        if op["state"] == "unknown" {
            Text(
                m.t(
                    "缺少完整回读证据。仅允许核对，不会重试或执行下一段。",
                    "Evidence is incomplete. Only readback is allowed. This operation cannot retry or advance.")
            )
            .foregroundStyle(Ink.tone("amber"))
            Button(m.t("核对本地证据", "Recheck evidence")) { m.operation(op) }.buttonStyle(ActionStyle())
        } else if op["state"] == "queued" {
            TimelineView(.periodic(from: .now, by: 1)) { context in
                let wait = max(0, op["due_at"].int - Int(context.date.timeIntervalSince1970))
                Button(wait > 0 ? m.t("等待 \(wait) 秒", "Wait \(wait)s") : m.t("演练下一段", "Rehearse next part")) {
                    m.operation(op)
                }
                .buttonStyle(ActionStyle(primary: true)).disabled(wait > 0)
            }
        }
        Text(m.t("演练只核对本地副本。没有外部发送或送达证明。", "Verification covers the local fixture only. No external send or delivery."))
            .captionStyle()
    }
}
