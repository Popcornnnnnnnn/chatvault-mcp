// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

private let destinations = ["browser", "side", "window"]

func importedSites(_ text: String) throws -> [Value] {
    let lines = text.split(whereSeparator: \.isNewline)
    guard !lines.isEmpty, lines.count <= 128 else { throw DeskFailure(code: "invalid_sites") }
    return try lines.map { line in
        let columns = line.split(whereSeparator: \.isWhitespace).map(String.init)
        guard columns.count == 2, destinations.contains(columns[1]) else { throw DeskFailure(code: "invalid_sites") }
        return ["host": .text(columns[0]), "destination": .text(columns[1]), "enabled": true]
    }
}

struct LinksPage: View {
    @EnvironmentObject var m: DeskModel
    @State var routes: Value
    @State private var pasted = ""
    @State private var url = ""
    @State private var article = ""
    @State private var kind: Value = "article"
    @State private var result = Value.null
    @State private var reading = Value.null
    var modified: Bool { routes != m.config["routes"] }
    var body: some View {
        HStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    tester
                    if reading == .null { editor }
                }.frame(maxWidth: 720, alignment: .leading).padding(24).frame(maxWidth: .infinity)
            }
            if reading != .null {
                DividerLine(vertical: true)
                VStack(spacing: 0) {
                    HStack {
                        Text(m.label("side")).bold()
                        Spacer()
                        IconButton("xmark", m.t("关闭阅读", "Close reader")) { reading = .null }
                    }.padding(16)
                    ArticleView(document: reading, zh: m.zh)
                }.frame(width: 330).background(Ink.paper)
            }
        }.background(Ink.wash)
            .onChange(of: url) { _ in
                result = .null
                reading = .null
            }
            .onChange(of: kind) { _ in
                result = .null
                reading = .null
            }
    }
    private var tester: some View {
        FormGroup(label: m.t("检查已保存的处理方式", "Check saved routing"), icon: "link") {
            Text(
                m.t(
                    "仅读取你提供的文本。工作台不会访问网址或启动浏览器。",
                    "Only text you supply is displayed. The workspace does not visit sites or launch a browser.")
            ).captionStyle()
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                TextField("https://example.invalid", text: $url).textFieldStyle(.roundedBorder).onSubmit {
                    check(false)
                }
                Picker(m.t("链接类型", "Link type"), selection: $kind.text) {
                    Text(m.label("article")).tag("article")
                    Text(m.label("website")).tag("website")
                }.fixedSize().labelsHidden()
            }
            DisclosureGroup(m.t("粘贴离线正文（可选）", "Paste offline text (optional)")) {
                TextEditor(text: $article).frame(height: 106).font(.body)
                    .accessibilityLabel(m.t("离线正文", "Offline text"))
            }
            HStack {
                Button(m.t("检查", "Check")) { check(false) }.buttonStyle(ActionStyle()).disabled(url.isEmpty)
                if result != .null {
                    Button(m.t("记录并预览", "Count and preview")) { check(true) }.buttonStyle(ActionStyle(primary: true))
                }
            }
            if result != .null {
                HStack {
                    Chip(m.label(result["destination"].string), "jade")
                    Text(result["host"].string).lineLimit(2)
                    Spacer()
                    Text("× \(m.data["visits"][result["host"].string].int)").captionStyle()
                }
                if result["destination"] == "browser" {
                    Text(
                        m.t(
                            "已选默认浏览器。可自行复制上方地址到浏览器。",
                            "Default browser selected. Copy the address above to a browser to continue.")
                    ).captionStyle()
                }
            }
        }
    }
    private var editor: some View {
        FormGroup(label: m.t("默认与站点规则", "Defaults and exact sites"), icon: "list.bullet") {
            HStack(spacing: 22) {
                Choice(m.label("article"), $routes.field("article"), destinations)
                Choice(m.label("website"), $routes.field("website"), destinations)
            }
            DividerLine()
            let sites = $routes.field("sites")
            ForEach(sites.wrappedValue.items.indices, id: \.self) { i in
                let row = sites.item(i)
                HStack {
                    Toggle(m.t("启用站点", "Enable site"), isOn: row.field("enabled").enabled).labelsHidden()
                    TextField(m.t("完整域名", "Exact domain"), text: row.field("host").text).textFieldStyle(.roundedBorder)
                    Choice(m.t("目标", "Route"), row.field("destination"), destinations)
                    Text("× \(m.data["visits"][row.wrappedValue["host"].string].int)").captionStyle()
                    IconButton("minus.circle", m.t("移除站点", "Remove site") + " \(i+1)") { routes["sites"].delete(i) }
                }
            }
            Button(m.t("添加站点", "Add site")) {
                routes["sites"].add(["host": "", "enabled": true, "destination": "side"])
            }.buttonStyle(ActionStyle()).disabled(routes["sites"].items.count >= 128)
            DisclosureGroup(m.t("批量导入", "Import site rules")) {
                VStack(alignment: .leading, spacing: 10) {
                    Text(
                        m.t(
                            "每行一个域名和处理方式（browser、side 或 window），以空格分隔。",
                            "One domain and route per line, separated by a space. Use browser, side or window.")
                    ).captionStyle()
                    Text("library.invalid side").font(.system(.caption, design: .monospaced))
                    TextEditor(text: $pasted).frame(height: 86).font(.body).accessibilityLabel(
                        m.t("站点规则", "Site rules"))
                    Button(m.t("添加到草稿", "Add to draft")) {
                        do {
                            let merged = routes["sites"].items + (try importedSites(pasted))
                            guard merged.count <= 128 else { throw DeskFailure(code: "invalid_sites") }
                            routes["sites"] = .list(merged)
                            pasted = ""
                        } catch { m.error = "invalid_sites" }
                    }.buttonStyle(ActionStyle())
                }.padding(.vertical, 8)
            }
            ReviewButton(disabled: !modified) { m.review(["kind": "settings", "routes": routes]) }
        }
    }
    private func check(_ record: Bool) {
        let args: Value = ["url": .text(url), "kind": kind]
        m.run {
            let response = try await m.request(record ? "visit" : "route", args)
            result = response
            if record {
                try await m.refresh()
                var document = response
                document["body"] = .text(article)
                switch response["destination"].string {
                case "side": reading = document
                case "window": m.separateReader?(document)
                default: m.message(m.t("已记录所选域名，浏览器由你自行打开。", "Domain counted. Open the browser manually."))
                }
            }
        }
    }
}

struct ArticleView: View {
    let document: Value
    let zh: Bool
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text(document["host"].string).font(.title3.bold())
                Text(zh ? "离线文本" : "Offline text").captionStyle()
                DividerLine()
                Text(
                    verbatim: document["body"].string.isEmpty
                        ? (zh ? "未提供离线正文。" : "No offline text supplied.") : document["body"].string
                )
                .textSelection(.enabled).lineSpacing(5).fixedSize(horizontal: false, vertical: true)
            }.frame(maxWidth: .infinity, alignment: .leading).padding(20)
        }.foregroundStyle(Ink.main).background(Ink.paper)
    }
}
