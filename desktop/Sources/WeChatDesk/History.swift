// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct HistoryPage: View {
    @EnvironmentObject var m: DeskModel
    @State private var query = ""
    @State private var peer: Value = ""
    var collection: String? {
        switch m.section {
        case .inbox, .recalls: return "recalls"
        case .payments: return "payments"
        case .notices: return "departures"
        default: return nil
        }
    }
    var list: [Value] {
        let kind = m.section == .moments ? "stories" : m.section.rawValue
        let data = m.data[kind].items
        return data.filter { item in
            if !peer.string.isEmpty && item["peer"] != peer { return false }
            if query.isEmpty { return true }
            let who = item["sender"].string + item["profile"].string + item["author"].string
            let terms = [
                item["display"].string, item["text"].string, item["body"].string, item["name"].string,
                m.name(who), m.name(item["peer"].string), m.label(item["kind"].string), m.label(item["topic"].string),
            ]
            return terms.contains { $0.localizedCaseInsensitiveContains(query) }
        }
    }
    var body: some View {
        if m.section == .log {
            DecisionsPage().id(m.refreshID)
        } else if m.section == .payments {
            PaymentsPage().id(m.refreshID)
        } else {
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    TextField(m.t("搜索当前列表", "Search current list"), text: $query)
                        .textFieldStyle(.roundedBorder).controlSize(.large).frame(maxWidth: 290)
                    if collection != nil { PeerFilter(peer: $peer) }
                    Spacer()
                    if let key = collection { CleanupMenu(collection: key, peer: peer) }
                    if m.section == .moments {
                        Chip(
                            m.skin["mute_moments"].bool ? m.t("默认静音", "Muted by default") : m.t("默认有声", "Sound on"),
                            icon: "play.rectangle")
                    }
                }.padding(.horizontal, 24).padding(.vertical, 16)
                let items = list
                if items.isEmpty {
                    Empty(
                        m.section.icon, m.t("当前没有可见记录", "No visible records"),
                        m.demo
                            ? m.t("检查筛选条件或载入本地示例。", "Check the filter or load local samples.")
                            : m.t("仅显示当前授权范围内的本地记录。", "Only authorized local records appear here."))
                } else {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 12) {
                            if m.section == .inbox || m.section == .recalls {
                                if m.skin["hints"].bool {
                                    Text(
                                        m.t(
                                            "消息和撤回记录使用同一份本地快照。清理会同时影响两处。",
                                            "Messages and recalls share a local archive. Cleanup affects both.")
                                    ).captionStyle()
                                }
                            }
                            if m.section == .notices {
                                Text(
                                    m.t(
                                        "私有提醒仅在工作台内可见。点按姓名查看资料。",
                                        "Alerts stay inside this workspace. Select a name for profile details.")
                                ).captionStyle()
                            }
                            ForEach(items, id: \.id) { item in
                                switch m.section {
                                case .groups: GroupCard(group: item)
                                case .moments: StoryCard(item: item)
                                case .notices: NoticeRow(item: item)
                                default: MessageCard(item: item)
                                }
                            }
                            if items.count >= ([SectionID.recalls, .inbox].contains(m.section) ? 100 : 50)
                                && m.section != .groups
                            {
                                Text(m.t("当前显示最近的一页。", "Showing the latest page.")).captionStyle()
                            }
                        }.padding(.horizontal, 24).padding(.top, 1).padding(.bottom, 24)
                    }
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity).background(Ink.wash)
        }
    }
}

struct PeerFilter: View {
    @EnvironmentObject var m: DeskModel
    @Binding var peer: Value
    var body: some View {
        Picker(m.t("会话", "Chat"), selection: $peer.text) {
            Text(m.t("全部会话", "All chats")).tag("")
            ForEach(m.contacts, id: \.id) { p in Text(m.name(p.id) + " · " + p.id).tag(p.id) }
        }.labelsHidden().frame(width: 166)
    }
}

struct CleanupMenu: View {
    @EnvironmentObject var m: DeskModel
    let collection: String
    let peer: Value
    var body: some View {
        Menu {
            if !peer.string.isEmpty {
                Button(m.t("清理此会话", "Clear this chat")) {
                    m.review(["kind": "clear", "collection": .text(collection), "peer": peer])
                }
            }
            Button(m.t("清理当前授权范围", "Clear current grant")) {
                m.review(["kind": "clear", "collection": .text(collection)])
            }
            Button(m.t("清理此账号所有授权范围", "Clear all grants for this account"), role: .destructive) {
                m.review(["kind": "clear", "collection": .text(collection), "all_epochs": true])
            }
        } label: {
            Text(m.t("清理", "Clear") + " · " + m.label(collection))
        }
        .fixedSize().accessibilityLabel(m.t("清理", "Clear") + " " + m.label(collection))
    }
}

private struct MessageCard: View {
    @EnvironmentObject var m: DeskModel
    let item: Value
    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            if item["state"] == "hidden" {
                Glyph(name: "eye.slash", tone: "slate")
                Text(m.t("隐藏至 ", "Hidden until ") + m.date(item["until"])).captionStyle()
                Spacer()
                Button(m.label("unhide")) { m.review(["kind": "unhide", "record": item["id"]]) }.buttonStyle(
                    ActionStyle())
            } else {
                Avatar(id: item["sender"].string, size: 38)
                VStack(alignment: .leading, spacing: 9) {
                    HStack(spacing: 8) {
                        Button(item["display"].string) { m.showProfile(item["sender"].string) }.buttonStyle(.plain)
                            .font(.system(size: 14, weight: .semibold)).lineLimit(1)
                        if item["peer"] != item["sender"] {
                            Text(m.name(item["peer"].string)).captionStyle().lineLimit(1)
                        }
                        if item["pinned"].bool { Chip(m.t("置顶", "Pinned"), "jade", icon: "pin.fill") }
                        Spacer()
                        if m.skin["timestamps"].bool { Text(m.date(item["at"])).captionStyle() }
                    }
                    HStack {
                        let kind = item["kind"].string
                        Chip(m.label(kind), kind, icon: m.kindIcon(kind))
                        if m.section == .recalls {
                            let state = m.label(item["state"].string)
                            if m.skin["badges"].bool {
                                Chip(state, m.skin["recall_color"].string)
                            } else {
                                Text(state).captionStyle()
                            }
                        }
                        if item["has_content"].bool && item["text"] == .null {
                            Text(m.t("内容已遮盖", "Content masked")).captionStyle()
                        }
                        if item["state"] == "missing_snapshot" && item["local_copy"].bool {
                            Text(m.t("保留本地副本", "Local copy kept")).captionStyle()
                        }
                    }
                    if !item["text"].string.isEmpty {
                        Text(item["text"].string).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                    }
                    HStack(spacing: 12) {
                        if m.demo && item["has_content"].bool && item["kind"] != "unknown" {
                            if item["kind"] == "video" && item["text"] != .null {
                                VideoButton(area: "chat", id: item.id)
                            }
                            if m.section == .inbox {
                                action("repeat")
                                if item["kind"] == "voice" { action("forward_voice") }
                            } else {
                                action("forward_recall")
                            }
                        }
                        Spacer(minLength: 4)
                        if m.section == .recalls {
                            Menu {
                                ForEach([300, 3600, 86400], id: \.self) { time in
                                    Button(m.t("\(time/60) 分钟", "\(time/60) min")) {
                                        m.review(["kind": "hide", "record": item["id"], "seconds": .number(time)])
                                    }
                                }
                            } label: {
                                Text(m.label("hide"))
                            }.fixedSize()
                        }
                        IconButton("trash", m.t("删除本地记录", "Delete local record")) {
                            m.review(["kind": "clear", "collection": "recalls", "record": item["id"]])
                        }
                    }
                }
            }
        }.slab()
    }
    private func action(_ kind: String) -> some View {
        Button(m.label(kind)) { m.panel = .relay(item, kind) }.buttonStyle(.link)
    }
}

private struct NoticeRow: View {
    @EnvironmentObject var m: DeskModel
    let item: Value
    var notice: String {
        let template: String
        switch item["topic"] {
        case "recall": template = m.config["recalls"]["notice"].string
        case "departure": template = m.config["departures"]["notice"].string
        default: template = m.paymentOptions(item["peer"].string)["body"].string
        }
        var fields = item["tokens"].fields.mapValues { m.label($0.string) }
        fields["sender"] = m.name(item["profile"].string)
        fields["peer"] = m.name(item["peer"].string)
        return render(template, with: fields)
    }
    var body: some View {
        HStack(spacing: 14) {
            Glyph(
                name: item["topic"] == "departure" ? "person.badge.minus" : "bell.fill",
                tone: item["topic"] == "recall" ? m.skin["recall_color"].string : "jade")
            VStack(alignment: .leading, spacing: 7) {
                let topic = item["topic"].string
                HStack {
                    Text(
                        item["title"] == item["topic"]
                            ? m.label(topic)
                            : (item["title"] == "Activity" ? m.t("收款动态", "Activity") : item["title"].string)
                    ).fontWeight(.semibold)
                    if item["title"] != item["topic"] { Chip(m.label(topic), "blue") }
                    Spacer()
                    Text(m.date(item["at"])).captionStyle()
                }
                Text(notice).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button(m.name(item["profile"].string)) { m.showProfile(item["profile"].string) }.buttonStyle(.link)
                    if item["peer"] != item["profile"] { Text(m.name(item["peer"].string)).captionStyle() }
                }
            }
        }.slab()
    }
}

private struct GroupCard: View {
    @EnvironmentObject var m: DeskModel
    let group: Value
    @State private var result: Value = .null
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Avatar(id: group.id)
                Text(group["name"].string).font(.title3.weight(.semibold))
                Chip(
                    group["complete"].bool ? m.t("完整", "Complete") : m.t("不完整", "Incomplete"),
                    group["complete"].bool ? "jade" : "amber")
                Spacer()
                Button(m.t("核对成员变化", "Compare roster")) {
                    m.run {
                        result = try await m.request("refresh", ["peer": group["id"]])
                        try await m.refresh()
                    }
                }.buttonStyle(ActionStyle()).disabled(!m.config["departures"]["enabled"].bool)
            }
            if result != .null {
                Text(
                    result["baseline"].bool
                        ? m.t("已建立基线，下次核对变化。", "Baseline saved. Compare again after a change.")
                        : (result["complete"].bool
                            ? m.t(
                                "新增 \(result["notices"].int) 条离群提醒", "New departure alerts · \(result["notices"].int)")
                            : m.t("无法安全比较。下次需要新的完整基线。", "Comparison unavailable. A new complete baseline is required."))
                ).captionStyle()
            }
            DividerLine()
            ForEach(group["members"].items, id: \.id) { member in
                HStack(spacing: 10) {
                    Avatar(id: member.id, size: 30)
                    Button(member["display"].string) { m.showProfile(member.id) }.buttonStyle(.plain).fontWeight(
                        .medium)
                    if member["color"] != .null {
                        Chip(m.label(member["role"].string), member["color"].string, icon: "checkmark.shield")
                    } else {
                        Text(m.label(member["role"].string)).captionStyle()
                    }
                    Spacer()
                    Text(member.id).captionStyle()
                }
            }
        }.slab()
    }
}

private struct StoryCard: View {
    @EnvironmentObject var m: DeskModel
    let item: Value
    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            Avatar(id: item["author"].string, size: 38)
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(m.name(item["author"].string)).bold()
                    let tag = item["classification"].string
                    Chip(tag == "unknown" ? m.t("未分类", "Unclassified") : m.label(tag), tag == "unknown" ? "slate" : tag)
                    Spacer()
                    Text(m.date(item["created"])).captionStyle()
                    Menu {
                        ForEach(["unknown", "enterprise", "ad"], id: \.self) { key in
                            Button(key == "unknown" ? m.t("取消分类", "Remove label") : m.label(key)) {
                                var skin = m.skin
                                if key == "unknown" {
                                    skin["classifications"].remove(item.id)
                                } else {
                                    skin["classifications"][item.id] = .text(key)
                                }
                                m.review(["kind": "settings", "appearance": skin])
                            }.disabled(key == tag)
                        }
                    } label: {
                        Text(m.t("分类", "Label"))
                    }.fixedSize()
                }
                Text(item["text"].string).fixedSize(horizontal: false, vertical: true)
                if item["video"].bool && m.demo { VideoButton(area: "moments", id: item.id) }
                if item["media_count"].int > 0 {
                    Label(
                        m.t("\(item["media_count"].int) 个媒体", "Media · \(item["media_count"].int)"),
                        systemImage: item["video"].bool ? "video" : "photo"
                    ).captionStyle()
                }
            }
        }.slab()
    }
}
