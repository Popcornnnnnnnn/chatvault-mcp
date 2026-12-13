// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

private func newCandidate() -> Value {
    ["id": .text(UUID().uuidString), "enabled": true, "parts": [["kind": "text", "text": ""]]]
}

struct RuleEditor: View {
    @EnvironmentObject var m: DeskModel
    @State private var binding: Value
    @State private var recipe: Value
    let creating: Bool
    init(_ row: Value, _ source: Value) {
        creating = source == .null
        let id = Value.text(UUID().uuidString)
        _binding = State(
            initialValue: creating
                ? ["id": id, "recipe": id, "scope": "dm", "peers": [], "exclude": [], "enabled": false] : row)
        _recipe = State(
            initialValue: creating
                ? [
                    "id": id, "title": "",
                    "match": [
                        "mode": "contains", "keywords": [""], "combine": "any", "triggers": ["text"],
                        "whitespace": "collapse", "case_sensitive": false, "omit": [],
                    ], "order": "sequential", "candidates": [newCandidate()],
                ] : source)
    }
    var body: some View {
        RowTitle(m.t("规则名称", "Rule name"))
        TextField(m.t("名称", "Name"), text: $recipe.field("title").text).textFieldStyle(.roundedBorder)
        if creating {
            Text(m.t("新建规则默认停用，保存后可单独启用。", "New rules start off. Enable them separately after saving.")).captionStyle()
            ScopeFields(row: $binding)
        } else {
            let bindings = m.rows.filter { $0["recipe"] == recipe["id"] }
            if bindings.count > 1 {
                Text(
                    m.t("同时修改共享此规则的会话", "This also edits the shared rule for") + " · "
                        + bindings.map(m.peerNames).joined(separator: " / ")
                )
                .foregroundStyle(Ink.tone("amber")).fixedSize(horizontal: false, vertical: true)
            }
        }
        DividerLine()
        MatchFields(match: $recipe.field("match"))
        DividerLine()
        HStack {
            RowTitle(m.t("候选回复", "Reply candidates"))
            Choice(m.t("选择顺序", "Selection"), $recipe.field("order"), ["sequential", "random"])
        }
        Text(
            m.t("可插入会话 {peer}、发送者 {sender}、类型 {kind} 或输入 {text}。", "Use {peer}, {sender}, {kind} or {text} in a reply.")
        ).captionStyle()
        ForEach(Array(recipe["candidates"].items.enumerated()), id: \.element.id) { i, _ in
            CandidateEditor(list: $recipe.field("candidates"), index: i)
        }
        Button(m.t("添加候选回复", "Add reply")) { recipe["candidates"].add(newCandidate()) }
            .buttonStyle(ActionStyle()).disabled(recipe["candidates"].items.count >= 12)
        DividerLine()
        RowTitle(m.t("时间限制", "Timing"))
        TimingFields(config: $recipe)
        ReviewButton(disabled: !valid) {
            var rule = recipe
            if rule["match"]["mode"] == "any" { rule["match"]["keywords"] = [] }
            var change: Value = ["kind": creating ? "create" : "edit", "recipe": rule]
            if creating { change["binding"] = binding }
            m.review(change)
        }
    }
    private var valid: Bool {
        let match = recipe["match"]
        if recipe["title"].string.trimmingCharacters(in: .whitespaces).isEmpty || match["triggers"].items.isEmpty {
            return false
        }
        if match["mode"] != "any" && (match["keywords"].items.isEmpty || match["keywords"].strings.contains("")) {
            return false
        }
        return recipe["candidates"].items.allSatisfy { candidate in
            candidate["parts"].items.allSatisfy {
                $0["kind"] != "text" || !$0["text"].string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
        }
    }
}

private struct MatchFields: View {
    @EnvironmentObject var m: DeskModel
    @Binding var match: Value
    var body: some View {
        RowTitle(m.t("任一触发方式", "Trigger on any of"))
        Options(values: $match.field("triggers"), options: ["text", "mention", "all", "tap"], triggers: true)
        HStack(spacing: 20) {
            Choice(m.t("匹配方式", "Match"), $match.field("mode"), ["any", "exact", "contains", "prefix", "regex"])
            if match["mode"] != "any" { Choice(m.t("关键词", "Keywords"), $match.field("combine"), ["any", "all"]) }
        }
        if match["mode"] != "any" {
            Words(label: m.t("关键词或表达式", "Keyword or expression"), values: $match.field("keywords"))
        }
        HStack(spacing: 20) {
            Choice(m.t("空白字符", "Whitespace"), $match.field("whitespace"), ["collapse", "keep", "remove"])
            Toggle(m.t("区分大小写", "Case sensitive"), isOn: $match.field("case_sensitive").enabled)
        }
        Words(label: m.t("排除词", "Excluded text"), values: $match.field("omit"))
    }
}

private struct Words: View {
    @EnvironmentObject var m: DeskModel
    let label: String
    @Binding var values: Value
    var body: some View {
        ForEach(values.items.indices, id: \.self) { i in
            HStack {
                TextField(label, text: $values.item(i).text).textFieldStyle(.roundedBorder)
                IconButton("minus.circle", m.t("移除", "Remove") + " " + label + " \(i+1)") { values.delete(i) }
            }
        }
        Button {
            values.add("")
        } label: {
            Label(label, systemImage: "plus.circle")
        }
        .buttonStyle(.link).disabled(values.items.count >= 12)
    }
}

struct Reorder: View {
    @EnvironmentObject var m: DeskModel
    @Binding var list: Value
    let index: Int
    let label: String
    var body: some View {
        HStack(spacing: 0) {
            IconButton("arrow.up", m.t("上移", "Move up") + " " + label) { list.move(index, by: -1) }.disabled(index == 0)
            IconButton("arrow.down", m.t("下移", "Move down") + " " + label) { list.move(index, by: 1) }.disabled(
                index + 1 >= list.items.count)
            IconButton("minus.circle", m.t("移除", "Remove") + " " + label) { list.delete(index) }.disabled(
                list.items.count <= 1)
        }
    }
}

private struct CandidateEditor: View {
    @EnvironmentObject var m: DeskModel
    @Binding var list: Value
    let index: Int
    var body: some View {
        let candidate = $list.item(index)
        let parts = candidate.field("parts")
        let title = m.t("候选 \(index+1)", "Reply \(index+1)")
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Toggle(title, isOn: candidate.field("enabled").enabled).fontWeight(.medium)
                Spacer()
                Reorder(list: $list, index: index, label: title)
            }
            ForEach(parts.wrappedValue.items.indices, id: \.self) { i in
                HStack {
                    let item = parts.item(i)
                    let kind = item.wrappedValue["kind"].string
                    Image(systemName: m.kindIcon(kind)).foregroundStyle(Ink.muted).accessibilityLabel(m.label(kind))
                    if kind == "text" {
                        TextField(m.t("回复模板", "Reply template"), text: item.field("text").text, axis: .vertical)
                            .lineLimit(1...5).textFieldStyle(.roundedBorder)
                    } else if kind == "image" {
                        Choice(m.label(kind), item.field("asset"), ["photo"] + (2...9).map { "photo-\($0)" })
                    } else {
                        Text(m.label(kind) + " · " + item.wrappedValue["asset"].string)
                    }
                    Spacer(minLength: 0)
                    Reorder(list: parts, index: i, label: m.t("段落", "Part") + " \(i+1)")
                }
            }
            Menu {
                Button(m.label("text")) { parts.wrappedValue.add(["kind": "text", "text": ""]) }
                if m.demo {
                    ForEach(["image", "voice", "file", "video"], id: \.self) { kind in
                        Button(m.label(kind)) {
                            parts.wrappedValue.add([
                                "kind": .text(kind), "asset": .text(kind == "image" ? "photo" : kind),
                            ])
                        }
                    }
                }
            } label: {
                Text(m.t("添加下一段", "Add next part"))
            }.fixedSize().disabled(parts.wrappedValue.items.count >= 8)
        }.slab(Ink.wash)
    }
}

struct ScopeFields: View {
    @EnvironmentObject var m: DeskModel
    @Binding var row: Value
    var body: some View {
        Choice(m.t("适用范围", "Scope"), $row.field("scope"), ["dm", "group", "all"])
        People(
            label: m.t("仅这些会话（空选为全部）", "Only these chats (empty includes all)"), values: $row.field("peers"),
            choices: m.eligible(row))
        People(label: m.t("排除会话或成员", "Exclude chats or senders"), values: $row.field("exclude"), choices: m.contacts)
    }
}

extension DeskModel {
    func eligible(_ row: Value) -> [Value] {
        contacts.filter {
            $0["joined"].bool && (row["scope"] == "all" || ($0["kind"] == "group") == (row["scope"] == "group"))
        }
    }
}

struct AssignmentEditor: View {
    @EnvironmentObject var m: DeskModel
    @State var row: Value
    var body: some View {
        RowTitle(m.title(row))
        ScopeFields(row: $row)
        ReviewButton { m.review(["kind": "assign", "binding": row]) }
    }
}

struct CopyEditor: View {
    @EnvironmentObject var m: DeskModel
    let row: Value
    let kind: String
    @State private var peers: Value = []
    var body: some View {
        RowTitle(m.title(row))
        Text(explanation).captionStyle()
        People(
            label: m.t("选择会话", "Select chats"), values: $peers,
            choices: m.eligible(row).filter { peer in
                if row["exclude"].items.contains(peer["id"]) { return false }
                if kind == "split" { return row["peers"].items.contains(peer["id"]) }
                return kind == "clone"
                    || !m.rows.contains { $0["recipe"] == row["recipe"] && $0["peers"].items.contains(peer["id"]) }
            })
        ReviewButton(
            disabled: peers.items.isEmpty || (kind == "split" && peers.items.count == row["peers"].items.count)
        ) {
            m.review(["kind": .text(kind), "row": row["id"], "peers": peers, "new_id": .text(UUID().uuidString)])
        }
    }
    var explanation: String {
        switch kind {
        case "share":
            return m.t("下次编辑将同步到所有共享范围，新范围默认停用。", "Edits affect every linked scope. The new scope starts off.")
        case "split":
            return m.t(
                "选中的会话将保留启用状态并独立编辑。原规则至少保留一个会话。",
                "Move selected chats to a separate copy with the same activation. Leave at least one chat.")
        default: return m.t("创建独立副本，默认停用。", "Create an independent copy that starts off.")
        }
    }
}
