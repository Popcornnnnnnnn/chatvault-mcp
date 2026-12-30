// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct RulePage: View {
    @EnvironmentObject var m: DeskModel
    @State private var query = ""
    @State private var filter = 0
    var filtered: [Value] {
        m.rows.filter { row in
            (filter == 0 || row["enabled"].bool == (filter == 1))
                && (query.isEmpty
                    || (m.title(row) + " " + m.peerNames(row) + " " + row.id).localizedCaseInsensitiveContains(query))
        }
    }
    var body: some View {
        HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 14) {
                TextField(m.t("搜索名称或会话", "Find a rule or chat"), text: $query)
                    .textFieldStyle(.roundedBorder).controlSize(.large)
                    .accessibilityLabel(m.t("搜索规则", "Search rules"))
                Picker(m.t("筛选", "Filter"), selection: $filter) {
                    Text(m.t("全部 \(m.rows.count)", "All \(m.rows.count)")).tag(0)
                    Text(m.t("启用", "On")).tag(1)
                    Text(m.t("停用", "Off")).tag(2)
                }.labelsHidden().pickerStyle(.segmented)
                HStack {
                    Text(m.t("优先级从上到下", "Highest priority first")).captionStyle()
                    Spacer()
                    if m.book["removed"] != .null {
                        Button(m.t("撤销移除", "Undo removal")) { m.review(["kind": "undo"]) }.buttonStyle(.link)
                    }
                }
                ScrollView {
                    VStack(spacing: 8) {
                        ForEach(filtered, id: \.id) { row in
                            RuleListRow(
                                row: row,
                                active: row.id == (filtered.first { $0.id == m.focusedRule } ?? filtered.first)?.id)
                        }
                        if filtered.isEmpty {
                            Empty(
                                "slider.horizontal.3", m.t("暂无规则", "No rules"),
                                m.t("可更改筛选或新建规则。", "Try a different filter or add a rule."))
                        }
                    }.padding(1)
                }
                Button {
                    m.switchSection(.settings)
                } label: {
                    HStack {
                        Image(systemName: "clock")
                        Text(m.config["schedule"]["timezone"].string)
                        Spacer()
                        Image(systemName: "chevron.right")
                    }.captionStyle().contentShape(Rectangle())
                }.buttonStyle(.plain).help(m.t("更改时间设置", "Change time settings"))
            }.padding(16).frame(width: 280).frame(maxHeight: .infinity).background(Ink.wash)
            DividerLine(vertical: true)
            if let chosen = filtered.first(where: { $0.id == m.focusedRule }) ?? filtered.first {
                RuleInspector(row: chosen).id(chosen.id + String(m.data["revision"].int))
            } else {
                Empty(
                    "wand.and.stars", m.t("从一条规则开始", "Start with one rule"),
                    m.t("新建规则，先试算再启用。", "Create a rule, test a message, then review activation."))
            }
        }
        .onChange(of: filtered.contains { $0.id == "launch" }) { visible in
            if !visible && m.guideStep == .rule { m.dismissGuide() }
        }
    }
}

private struct RuleListRow: View {
    @EnvironmentObject var m: DeskModel
    let row: Value
    var index: Int { m.rows.firstIndex { $0.id == row.id } ?? 0 }
    let active: Bool
    var body: some View {
        Button {
            if m.guideStep == .rule && row.id != "launch" { m.dismissGuide() }
            m.focusedRule = row.id
        } label: {
            VStack(alignment: .leading, spacing: 11) {
                HStack(spacing: 8) {
                    Text(String(format: "%02d", index + 1)).font(
                        .system(size: 11, weight: .semibold, design: .monospaced)
                    )
                    .foregroundStyle(active ? Ink.accent : Ink.muted)
                    Text(m.title(row)).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                    Spacer(minLength: 3)
                    Chip(m.active(row["enabled"].bool), row["enabled"].bool ? "jade" : "slate")
                }
                Label(m.peerNames(row), systemImage: row["scope"] == "group" ? "person.2" : "person").captionStyle()
                    .lineLimit(1)
                HStack(spacing: 5) {
                    let rule = m.recipe(row)
                    Text(m.label(rule["match"]["mode"].string))
                    Text("·")
                    Text(
                        m.t(
                            "\(rule["candidates"].items.count) 个候选",
                            rule["candidates"].items.count == 1
                                ? "1 reply" : "\(rule["candidates"].items.count) replies"))
                }.captionStyle()
            }.padding(13).frame(maxWidth: .infinity, alignment: .leading)
                .background(active ? Ink.selected : Ink.paper, in: RoundedRectangle(cornerRadius: 11))
                .overlay(
                    RoundedRectangle(cornerRadius: 11).stroke(
                        active ? Ink.accent : Ink.line, lineWidth: active ? 1.3 : 1)
                )
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(active ? .isSelected : [])
    }
}

struct RuleInspector: View {
    @EnvironmentObject var m: DeskModel
    let row: Value
    var rule: Value { m.recipe(row) }
    var matcher: Value { rule["match"] }
    var candidates: [Value] { rule["candidates"].items }
    var enabled: Bool { row["enabled"].bool }
    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    HStack(spacing: 12) {
                        Glyph(name: row["scope"] == "group" ? "person.2.fill" : "bubble.left.fill", size: 44)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(m.title(row)).font(.system(size: 19, weight: .semibold)).lineLimit(2)
                            Text(m.peerNames(row)).captionStyle().lineLimit(1)
                        }
                        Spacer(minLength: 5)
                        Button(enabled ? m.t("停用", "Disable") : m.t("启用规则", "Enable")) {
                            m.review(["kind": "enable", "row": row["id"], "enabled": .flag(!enabled)])
                        }.buttonStyle(ActionStyle(primary: !enabled))
                        RuleActions(row: row)
                    }
                    HStack(spacing: 9) {
                        Button {
                            m.panel = .rule(row, rule)
                        } label: {
                            Label(m.t("编辑", "Edit"), systemImage: "pencil")
                        }
                        .buttonStyle(ActionStyle())
                        Button {
                            m.panel = .assign(row)
                        } label: {
                            Label(m.t("适用范围", "Scope"), systemImage: "person.crop.rectangle.stack")
                        }
                        .buttonStyle(ActionStyle())
                        let shared = m.rows.filter { $0["recipe"] == row["recipe"] }.count
                        if shared > 1 { Chip("\(shared) × " + m.t("共享", "Shared"), "blue", icon: "link") }
                        Spacer()
                        IconButton("arrow.up", m.t("提高优先级", "Move up")) { m.shift(row.id, by: -1) }.disabled(
                            m.rows.first == row)
                        IconButton("arrow.down", m.t("降低优先级", "Move down")) { m.shift(row.id, by: 1) }.disabled(
                            m.rows.last == row)
                    }
                    DividerLine()
                    VStack(alignment: .leading, spacing: 11) {
                        RowTitle(m.t("触发条件", "When a message arrives"))
                        HStack(spacing: 7) {
                            ForEach(matcher["triggers"].strings, id: \.self) { item in Chip(m.trigger(item), "blue") }
                        }
                        if matcher["mode"] != "any" {
                            HStack(spacing: 7) {
                                Text(m.label(matcher["mode"].string) + " · " + m.label(matcher["combine"].string))
                                    .captionStyle()
                                Text(matcher["keywords"].strings.joined(separator: "  /  ")).fontWeight(.medium)
                                    .lineLimit(2)
                            }
                        }
                        if !matcher["omit"].items.isEmpty {
                            Text(m.t("排除", "Exclude") + "  " + matcher["omit"].strings.joined(separator: ", "))
                                .captionStyle()
                        }
                    }
                    VStack(spacing: 10) {
                        HStack {
                            RowTitle(m.t("候选回复", "Reply candidates"))
                            Chip(
                                m.label(rule["order"].string), "violet",
                                icon: rule["order"] == "random" ? "shuffle" : "arrow.down")
                        }
                        ForEach(Array(candidates.enumerated()), id: \.element.id) { index, item in
                            HStack(alignment: .top, spacing: 11) {
                                Text("\(index+1)").font(.system(size: 11, weight: .semibold, design: .rounded))
                                    .frame(width: 22, height: 22).foregroundStyle(Ink.accent).background(
                                        Ink.selected, in: Circle())
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(Array(item["parts"].items.enumerated()), id: \.offset) { _, part in
                                        if part["kind"] == "text" {
                                            Text(part["text"].string).font(.system(size: 14)).lineSpacing(3).fixedSize(
                                                horizontal: false, vertical: true)
                                        } else {
                                            Chip(
                                                m.label(part["kind"].string) + "  ·  " + part["asset"].string, "amber",
                                                icon: "paperclip")
                                        }
                                    }
                                }.padding(.top, 2)
                                Spacer(minLength: 0)
                                if !item["enabled"].bool { Chip(m.active(false)) }
                            }.slab(Ink.wash, padding: 12)
                        }
                    }
                    timing
                }.padding(24)
            }
            DividerLine()
            Trial(row: row)
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    private var timing: some View {
        let delay = rule["delay"] == .null ? m.config["schedule"]["delay"] : rule["delay"]
        let window = rule["window"] == .null ? m.config["schedule"]["window"] : rule["window"]
        return HStack(spacing: 7) {
            Image(systemName: "clock")
            Text(window == .null ? m.t("全天", "All day") : "\(civil(window["start"].int)) – \(civil(window["end"].int))")
            Text("·")
            Text(m.label(delay["mode"].string))
            if delay["mode"] != "immediate" { Text("\(delay["seconds"].int)s") }
        }.captionStyle()
    }
}

func civil(_ minutes: Int) -> String { String(format: "%02d:%02d", minutes / 60, minutes % 60) }

struct RuleActions: View {
    @EnvironmentObject var m: DeskModel
    let row: Value
    var body: some View {
        Menu {
            ForEach(["share", "clone", "split"], id: \.self) { kind in
                Button(m.label(kind)) { m.panel = .copy(row, kind) }.disabled(
                    kind == "split" && row["peers"].items.count < 2)
            }
            Divider()
            Button(m.t("移除规则", "Remove rule"), role: .destructive) { m.review(["kind": "remove", "row": row["id"]]) }
        } label: {
            Image(systemName: "ellipsis.circle").font(.title3)
        }
        .menuIndicator(.hidden).menuStyle(.borderlessButton).fixedSize().accessibilityLabel(m.t("规则操作", "Rule actions"))
    }
}

private struct Trial: View {
    @EnvironmentObject var m: DeskModel
    let row: Value
    @State private var text = ""
    @State private var target = ""
    @State private var trigger = "text"
    @State private var response = Value.null
    var guided: Bool { m.demo && m.guideStep == .rule && row.id == "launch" }
    var peers: [Value] {
        m.contacts.filter { item in
            item["joined"].bool && (row["peers"].items.isEmpty || row["peers"].strings.contains(item.id))
                && (row["scope"] == "all" || (item["kind"] == "group") == (row["scope"] == "group"))
        }
    }
    var selected: String { peers.first(where: { $0.id == target })?.id ?? peers.first?.id ?? "" }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                RowTitle(m.t("规则试算", "Test matching"))
                Picker(m.t("会话", "Chat"), selection: Binding(get: { selected }, set: { target = $0 })) {
                    ForEach(peers, id: \.id) { item in
                        let name = m.name(item.id)
                        let duplicate = peers.contains { $0.id != item.id && m.name($0.id) == name }
                        Text(duplicate ? name + " · " + item.id : name).tag(item.id)
                    }
                }.frame(maxWidth: 205).labelsHidden().help(selected).accessibilityValue(
                    m.name(selected) + " · " + selected)
                Picker(m.t("触发方式", "Trigger"), selection: $trigger) {
                    ForEach(["text", "mention", "all", "tap"], id: \.self) { key in Text(m.trigger(key)).tag(key) }
                }.labelsHidden().frame(width: 104)
            }
            HStack(spacing: 10) {
                TextField(m.t("输入合成消息", "Type a sample message"), text: $text).textFieldStyle(.roundedBorder)
                    .controlSize(.large)
                Button(m.t("试算本条", "Test rule")) { test(false) }.buttonStyle(ActionStyle(primary: guided)).disabled(!valid)
                if m.demo && !guided {
                    Button(m.t("本地演练", "Rehearse")) { test(true) }.buttonStyle(ActionStyle(primary: true)).disabled(
                        !valid)
                }
            }
            if response != .null {
                let result = response["preview"].items.map {
                    $0["kind"] == "text" ? $0["text"].string : m.label($0["kind"].string)
                }.joined(separator: "  ·  ")
                Text(
                    [m.label(response["reason"].string), response["rule"].string, result].filter { !$0.isEmpty }.joined(
                        separator: "  ·  ")
                )
                .captionStyle().lineLimit(3)
            } else if guided {
                Text(m.t("可修改示例消息再试。", "Edit the sample to try a different message.")).captionStyle()
            } else {
                Text(
                    m.t(
                        "只试算选中规则，不写记录。演练按已启用顺序匹配。",
                        "Test this rule without saving. Rehearsal uses active rules in order.")
                ).captionStyle()
            }
        }.padding(.horizontal, 24).padding(.vertical, 16)
            .onAppear {
                if text.isEmpty && guided { text = m.guideSampleText }
            }
            .onChange(of: text) { _ in response = .null }
            .onChange(of: target) { _ in response = .null }
            .onChange(of: trigger) { _ in response = .null }
    }
    var valid: Bool { !selected.isEmpty && (trigger == "tap" || !text.trimmingCharacters(in: .whitespaces).isEmpty) }
    func test(_ save: Bool) {
        let group = m.data["groups"].items.first { $0.id == selected }
        let sender = group?["members"].items.first { $0.id != m.data["actor"].string }?.id ?? selected
        let data: Value = [
            "event": "message", "event_id": .text(UUID().uuidString),
            "occurred": .number(Int(Date().timeIntervalSince1970)),
            "kind": trigger == "tap" ? "tap" : "text", "peer": .text(selected), "sender": .text(sender),
            "text": .text(text), "triggers": [.text(trigger)],
        ]
        m.run {
            let reply = try await m.request(
                save ? "observe" : "try_rule", save ? ["observation": data] : ["message": data, "row": row["id"]])
            if save { try await m.refresh() }
            response = reply
            if reply["operation_id"] != .null {
                m.panel = .receipt(try await m.request("receipt", ["operation_id": reply["operation_id"]]))
            }
        }
    }
}
