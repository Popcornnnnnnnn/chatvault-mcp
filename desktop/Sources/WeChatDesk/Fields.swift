// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

extension Binding where Value == WeChatDesk.Value {
    func field(_ key: String) -> Binding<Value> {
        Binding(get: { wrappedValue[key] }, set: { wrappedValue[key] = $0 })
    }
    func item(_ i: Int) -> Binding<Value> {
        Binding(get: { wrappedValue[i] }, set: { wrappedValue[i] = $0 })
    }
    var text: Binding<String> { Binding<String>(get: { wrappedValue.string }, set: { wrappedValue = .text($0) }) }
    var enabled: Binding<Bool> { Binding<Bool>(get: { wrappedValue.bool }, set: { wrappedValue = .flag($0) }) }
    var number: Binding<Int> { Binding<Int>(get: { wrappedValue.int }, set: { wrappedValue = .number($0) }) }
    func has(_ id: Value) -> Binding<Bool> {
        Binding<Bool>(
            get: { wrappedValue.items.contains(id) },
            set: { included in
                var values = wrappedValue.items.filter { $0 != id }
                if included { values.append(id) }
                wrappedValue = .list(values)
            })
    }
    func optional(_ value: Value) -> Binding<Bool> {
        Binding<Bool>(get: { wrappedValue != .null }, set: { wrappedValue = $0 ? value : .null })
    }
}

extension Value {
    mutating func remove(_ key: String) {
        var dict = fields
        dict.removeValue(forKey: key)
        self = .object(dict)
    }
    mutating func move(_ index: Int, by direction: Int) {
        var values = items
        guard values.indices.contains(index), values.indices.contains(index + direction) else { return }
        values.swapAt(index, index + direction)
        self = .list(values)
    }
    mutating func delete(_ index: Int) {
        var values = items
        guard values.indices.contains(index) else { return }
        values.remove(at: index)
        self = .list(values)
    }
    mutating func add(_ value: Value) { self = .list(items + [value]) }
}

struct Choice: View {
    @EnvironmentObject var m: DeskModel
    let title: String
    @Binding var value: Value
    let options: [String]
    init(_ title: String, _ value: Binding<Value>, _ options: [String]) {
        self.title = title
        _value = value
        self.options = options
    }
    var body: some View {
        Picker(title, selection: $value.text) {
            ForEach(options, id: \.self) { key in Text(m.label(key)).tag(key) }
        }.fixedSize()
    }
}

struct Options: View {
    @EnvironmentObject var m: DeskModel
    @Binding var values: Value
    let options: [String]
    var triggers = false
    var body: some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 124), alignment: .leading)], alignment: .leading, spacing: 10) {
            ForEach(options, id: \.self) { key in
                Toggle(triggers ? m.trigger(key) : m.label(key), isOn: $values.has(.text(key)))
            }
        }
    }
}

struct People: View {
    @EnvironmentObject var m: DeskModel
    let label: String
    @Binding var values: Value
    let choices: [Value]
    @State private var query = ""
    var body: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: 8) {
                if choices.count > 6 {
                    TextField(m.t("查找名称或 ID", "Find name or ID"), text: $query).textFieldStyle(.roundedBorder)
                }
                let missing = values.strings.filter { key in !choices.contains { $0.id == key } }
                ForEach(missing, id: \.self) { key in
                    Toggle(
                        key + " · " + m.t("当前不可选，请移除", "Unavailable, remove to continue"), isOn: $values.has(.text(key))
                    )
                    .foregroundStyle(Ink.tone("rose"))
                }
                ForEach(
                    choices.filter {
                        query.isEmpty || (m.name($0.id) + " " + $0.id).localizedCaseInsensitiveContains(query)
                    }, id: \.id
                ) { person in
                    Toggle(isOn: $values.has(person["id"])) {
                        HStack {
                            Text(m.name(person.id))
                            Text(person.id).captionStyle().lineLimit(1)
                        }
                    }
                }
                if choices.isEmpty { Text(m.t("无可选会话", "No eligible chats")).captionStyle() }
            }.padding(.top, 6).frame(maxWidth: .infinity, alignment: .leading)
        } label: {
            HStack {
                Text(label)
                Spacer()
                Text(values.strings.map(m.name).joined(separator: " · ")).captionStyle().lineLimit(1)
                Chip(String(values.items.count))
            }
        }
    }
}

struct PersonChoice: View {
    @EnvironmentObject var m: DeskModel
    let title: String
    @Binding var selected: Value
    let choices: [Value]
    var body: some View {
        Picker(title, selection: $selected.text) {
            Text(m.t("选择会话", "Select a chat")).tag("")
            ForEach(choices, id: \.id) { p in Text(m.name(p.id) + " · " + p.id).tag(p.id) }
        }
    }
}

struct CountField: View {
    let title: String
    @Binding var value: Value
    var body: some View {
        HStack {
            Text(title)
            TextField(title, value: $value.number, format: .number.grouping(.never)).labelsHidden()
                .multilineTextAlignment(.trailing).textFieldStyle(.roundedBorder).frame(width: 76)
        }
    }
}

struct ClockField: View {
    @EnvironmentObject var m: DeskModel
    let title: String
    @Binding var value: Value
    var body: some View {
        HStack(spacing: 2) {
            Text(title).padding(.trailing, 4)
            Picker(
                title + " " + m.t("时", "hour"),
                selection: Binding(get: { value.int / 60 }, set: { value = .number($0 * 60 + value.int % 60) })
            ) {
                ForEach(0..<24) { Text(String(format: "%02d", $0)).tag($0) }
            }.labelsHidden().frame(width: 56)
            Text("∶")
            Picker(
                title + " " + m.t("分", "minute"),
                selection: Binding(get: { value.int % 60 }, set: { value = .number(60 * (value.int / 60) + $0) })
            ) {
                ForEach(0..<60) { Text(String(format: "%02d", $0)).tag($0) }
            }.labelsHidden().frame(width: 56)
        }
    }
}

struct WindowFields: View {
    @EnvironmentObject var m: DeskModel
    let label: String
    @Binding var window: Value
    var body: some View {
        Toggle(label, isOn: $window.optional(["start": 540, "end": 1020, "days": [0, 1, 2, 3, 4, 5, 6]]))
        if window != .null {
            HStack(spacing: 18) {
                ClockField(title: m.t("开始", "Start"), value: $window.field("start"))
                ClockField(title: m.t("结束", "End"), value: $window.field("end"))
            }
            HStack(spacing: 12) {
                ForEach(0..<7) { i in
                    let day =
                        m.zh
                        ? ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][i]
                        : ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][i]
                    Toggle(day, isOn: $window.field("days").has(.number(i)))
                }
            }
            Text(m.t("使用账号时区。跨午夜的时段归入开始日。", "Uses the account time zone. Overnight windows belong to their start day."))
                .captionStyle()
        }
    }
}

struct TimingFields: View {
    @EnvironmentObject var m: DeskModel
    @Binding var config: Value
    var defaults = false
    var peer = false
    var body: some View {
        if !peer {
            WindowFields(
                label: defaults ? m.t("限制生效时间", "Limit active hours") : m.t("进一步限制生效时间", "Narrow active hours"),
                window: $config.field("window"))
        }
        if !defaults {
            Toggle(
                m.t("单独设置延迟", "Override delay"),
                isOn: $config.field("delay").optional(["mode": "immediate", "seconds": 0]))
        }
        if config["delay"] != .null {
            HStack(spacing: 12) {
                Picker(
                    m.t("延迟", "Delay"),
                    selection: Binding(
                        get: { config["delay"]["mode"].string },
                        set: { mode in
                            switch mode {
                            case "fixed": config["delay"] = ["mode": "fixed", "seconds": 5]
                            case "random": config["delay"] = ["mode": "random", "seconds": 2, "maximum": 10]
                            default: config["delay"] = ["mode": "immediate", "seconds": 0]
                            }
                        })
                ) {
                    ForEach(["immediate", "fixed", "random"], id: \.self) { mode in Text(m.label(mode)).tag(mode) }
                }.fixedSize()
                if config["delay"]["mode"] != "immediate" {
                    CountField(title: m.t("秒", "Seconds"), value: $config.field("delay").field("seconds"))
                }
                if config["delay"]["mode"] == "random" {
                    CountField(title: m.t("上限", "Max"), value: $config.field("delay").field("maximum"))
                }
            }
        }
        if !defaults {
            Toggle(m.t("单独设置间隔", "Override interval"), isOn: $config.field("interval").optional(0))
        }
        if config["interval"] != .null {
            CountField(
                title: m.t("同一会话最短间隔（秒）", "Minimum seconds between replies to a chat"), value: $config.field("interval")
            )
        }
    }
}
