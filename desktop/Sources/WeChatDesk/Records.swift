// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

func amount(_ minor: Int, _ currency: String) -> String {
    currency + " " + String(minor / 100) + "." + String(format: "%02d", minor % 100)
}

struct PaymentsPage: View {
    @EnvironmentObject var m: DeskModel
    @State private var peer: Value = ""
    @State private var page = Value.null
    var masked: Bool { m.revealed == .null }
    var result: Value { masked ? (page == .null ? m.data["payments"] : page) : m.revealed }
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                HStack(spacing: 12) {
                    PeerFilter(peer: $peer)
                    Spacer()
                    Button {
                        load(0, show: masked)
                    } label: {
                        Label(
                            masked ? m.t("显示金额", "Reveal amounts") : m.t("隐藏金额", "Hide amounts"),
                            systemImage: masked ? "eye" : "eye.slash")
                    }.buttonStyle(ActionStyle())
                    CleanupMenu(collection: "payments", peer: peer)
                }
                HStack(spacing: 10) {
                    ForEach(["received", "unknown", "returned", "expired"], id: \.self) { key in
                        VStack(alignment: .leading, spacing: 10) {
                            Text(m.label(key)).captionStyle()
                            Text(String(result["counts"][key].int)).font(.system(size: 22, weight: .semibold))
                                .foregroundStyle(Ink.tone(key)).monospacedDigit()
                        }.frame(maxWidth: .infinity, alignment: .leading).slab()
                    }
                }
                if masked {
                    Label(
                        m.t("金额已隐藏。仅有明确收款证据的金额计入合计。", "Amounts are hidden. Totals require documented receipts."),
                        systemImage: "lock"
                    ).captionStyle()
                } else {
                    let totals = result["totals_minor"]
                    Text(
                        m.t("有证据的收款合计", "Documented totals") + "   "
                            + (totals.fields.isEmpty
                                ? "—"
                                : totals.fields.keys.sorted().map { amount(totals[$0].int, $0) }.joined(
                                    separator: "  ·  "))
                    )
                    .font(.headline).monospacedDigit()
                }
                if result["items"].items.isEmpty {
                    Empty(
                        "wallet.pass", m.t("暂无记录", "No payments"),
                        m.t("仅记录本地提供的信号。", "This view uses only supplied observations."))
                }
                ForEach(result["items"].items, id: \.id) { p in
                    HStack(spacing: 14) {
                        let kind = p["kind"].string
                        Glyph(name: m.kindIcon(kind), tone: kind, size: 42)
                        VStack(alignment: .leading, spacing: 7) {
                            HStack {
                                Text(m.name(p["sender"].string)).fontWeight(.semibold)
                                Text(m.label(kind)).captionStyle()
                                Chip(m.label(p["outcome"].string), p["outcome"].string)
                                if p["documented"].bool {
                                    Image(systemName: "checkmark.seal").accessibilityLabel(
                                        m.t("有结果证据", "Documented outcome"))
                                }
                            }
                            Text(m.name(p["peer"].string) + " · " + m.date(p["updated"])).captionStyle()
                        }
                        Spacer()
                        if p["amount_minor"] != .null {
                            Text(amount(p["amount_minor"].int, p["currency"].string)).monospacedDigit().fontWeight(
                                .medium)
                        }
                        if m.demo {
                            IconButton("arrowshape.turn.up.right", m.label("forward_payment")) {
                                m.panel = .relay(p, "forward_payment")
                            }
                        }
                        IconButton("trash", m.t("清除此条收款记录", "Remove this payment record")) {
                            m.review(["kind": "clear", "collection": "payments", "record": p["id"]])
                        }
                    }.slab()
                }
                Pages(page: result) { load($0, show: !masked) }
            }.padding(24)
        }.background(Ink.wash)
            .onChange(of: peer) { _ in load(0, show: false) }
    }
    func load(_ start: Int, show: Bool) {
        if !show { m.revealed = .null }
        var args: Value = ["offset": .number(start)]
        if !peer.string.isEmpty { args["peer"] = peer }
        m.run {
            let reply = try await m.request(show ? "reveal" : "payments", args)
            if show { m.revealed = reply } else { page = reply }
        }
    }
}

private struct Pages: View {
    @EnvironmentObject var m: DeskModel
    let page: Value
    let change: (Int) -> Void
    var body: some View {
        let offset = page["offset"].int
        if page["has_more"].bool || offset > 0 {
            HStack {
                IconButton("chevron.left", m.t("上一页", "Previous page")) { change(max(0, offset - 50)) }.disabled(
                    offset == 0)
                Text("\(offset+1) – \(offset+page["items"].items.count) / \(page["total"].int)").captionStyle()
                IconButton("chevron.right", m.t("下一页", "Next page")) { change(offset + 50) }.disabled(
                    !page["has_more"].bool)
            }.frame(maxWidth: .infinity)
        }
    }
}

struct DecisionsPage: View {
    @EnvironmentObject var m: DeskModel
    @State private var peer: Value = ""
    @State private var query = ""
    @State private var status = ""
    @State private var page = Value.null
    @State private var operations = false
    var result: Value { page == .null ? m.data["decisions"] : page }
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 12) {
                Picker(m.t("查看", "View"), selection: $operations) {
                    Text(m.t("决策", "Decisions")).tag(false)
                    Text(m.t("演练回执", "Receipts")).tag(true)
                }.pickerStyle(.segmented).labelsHidden().frame(maxWidth: 260)
                Spacer()
                if !operations { CleanupMenu(collection: "decisions", peer: peer) }
            }
            if operations {
                Text(
                    m.t(
                        "仅显示最近 100 个本地演练。清除决策记录后仍可核对回执。",
                        "Up to 100 recent rehearsals. Clearing decisions preserves receipts.")
                ).captionStyle()
            } else {
                HStack(spacing: 10) {
                    TextField(m.t("输入会话 ID、规则 ID 或原因", "Chat ID, rule ID or reason"), text: $query)
                        .textFieldStyle(.roundedBorder).controlSize(.large).onSubmit { load(0) }
                    PeerFilter(peer: $peer)
                    Picker(m.t("状态", "Status"), selection: $status) {
                        Text(m.t("所有状态", "Any status")).tag("")
                        ForEach(
                            ["queued", "skipped", "simulated", "blocked", "local_only", "unknown", "retired"],
                            id: \.self
                        ) { k in Text(m.label(k)).tag(k) }
                    }.labelsHidden().frame(width: 140)
                    Button(m.t("筛选", "Filter")) { load(0) }.buttonStyle(ActionStyle())
                }
                Text(
                    m.t(
                        "共 \(result["total"].int) 条。决策记录不包含消息正文。",
                        "\(result["total"].int) results. Decisions contain no message text.")
                ).captionStyle()
            }
            ScrollView {
                LazyVStack(spacing: 10) {
                    if operations {
                        ForEach(Array(m.data["operations"].items.enumerated()), id: \.offset) { _, op in
                            HStack {
                                Text(m.label(op["action"].string))
                                Text(m.name(op["destination"].string)).captionStyle()
                                Spacer()
                                Text(m.date(op["due_at"])).captionStyle()
                                Chip(m.label(op["state"].string), op["state"].string)
                                Button(m.t("回执", "Receipt")) { m.showReceipt(op["operation_id"].string) }.buttonStyle(
                                    .link)
                            }.slab()
                        }
                    } else {
                        ForEach(Array(result["items"].items.enumerated()), id: \.offset) { _, item in
                            HStack(spacing: 12) {
                                Avatar(id: item["peer"].string)
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(m.name(item["peer"].string)).fontWeight(.medium)
                                    Text(item["peer"].string + " · " + m.date(item["at"])).captionStyle()
                                }
                                Spacer()
                                if item["rule"] != .null { Text(item["rule"].string).lineLimit(1).captionStyle() }
                                Text(m.label(item["reason"].string)).captionStyle()
                                Chip(m.label(item["status"].string), item["status"].string)
                                if item["operation"] != .null {
                                    Button(m.t("回执", "Receipt")) { m.showReceipt(item["operation"].string) }
                                        .buttonStyle(.link)
                                }
                            }.slab()
                        }
                        Pages(page: result, change: load)
                    }
                    if (operations ? m.data["operations"] : result["items"]).items.isEmpty {
                        Empty(
                            "list.bullet.rectangle", m.t("暂无记录", "No records"),
                            m.t("试算不会留下决策记录。", "Tests leave no decision history."))
                    }
                }.padding(1)
            }
        }.padding(24).background(Ink.wash)
    }
    private func load(_ start: Int) {
        var args: Value = ["offset": .number(start), "query": .text(query)]
        if !peer.string.isEmpty { args["peer"] = peer }
        if !status.isEmpty { args["status"] = .text(status) }
        m.run { page = try await m.request("decisions", args) }
    }
}
