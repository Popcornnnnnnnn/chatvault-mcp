// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

struct DeskRoot: View {
    @ObservedObject var model: DeskModel
    var body: some View {
        ZStack {
            Ink.paper.ignoresSafeArea()
            if model.locked {
                VStack(spacing: 18) {
                    Glyph(name: "lock.fill", size: 54)
                    Text(model.t("本地工作台已锁定", "Workspace locked")).font(.title2.bold())
                    Button(model.t("重新核对权限", "Recheck access")) {
                        model.run {
                            if model.selected.isEmpty {
                                try await model.start()
                            } else {
                                try await model.choose(model.selected)
                            }
                        }
                    }.buttonStyle(ActionStyle(primary: true))
                }
            } else if model.selected.isEmpty || model.data == .null {
                ProfilesPage().disabled(model.servicePanel || model.busy).accessibilityHidden(model.servicePanel)
            } else {
                HStack(spacing: 0) {
                    Sidebar().frame(width: 205).background(Ink.side)
                    DividerLine(vertical: true)
                    VStack(spacing: 0) {
                        Toolbar()
                        DividerLine()
                        if model.demo, let step = model.guideStep {
                            GuideCard(step: step)
                            DividerLine()
                        }
                        page.id(model.selected + model.section.id + model.data["view_stamp"].string)
                    }.frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                .disabled(model.modal || model.busy)
                .accessibilityHidden(model.modal)
                if let panel = model.panel {
                    PanelLayer(panel: panel).disabled(model.reviewing != nil).accessibilityHidden(
                        model.reviewing != nil)
                }
                if let review = model.reviewing { ConfirmationPanel(review: review) }
            }
            if model.servicePanel && !model.locked { MaintenancePanel() }
            if !model.error.isEmpty || !model.note.isEmpty {
                VStack {
                    Spacer()
                    HStack(spacing: 10) {
                        Image(
                            systemName: model.error.isEmpty ? "checkmark.circle.fill" : "exclamationmark.triangle.fill"
                        )
                        .foregroundStyle(model.error.isEmpty ? Ink.accent : Ink.tone("rose"))
                        Text(model.error.isEmpty ? model.note : model.issue(model.error))
                            .font(.system(size: 13, weight: .medium)).fixedSize(horizontal: false, vertical: true)
                        IconButton("xmark", model.t("关闭", "Dismiss")) {
                            model.error = ""
                            model.note = ""
                        }
                    }.slab(Ink.paper, padding: 8).shadow(color: .black.opacity(0.15), radius: 12, y: 3).frame(
                        maxWidth: 600)
                }.padding(.bottom, 18)
            }
            if model.busy {
                VStack {
                    ProgressView().progressViewStyle(.linear).tint(Ink.accent)
                    Spacer()
                }
                .allowsHitTesting(false)
            }
        }.foregroundStyle(Ink.main).tint(Ink.accent)
            .environmentObject(model)
            .environment(\.locale, Locale(identifier: model.zh ? "zh_CN" : "en_US"))
            .environment(\.colorScheme, model.theme ?? systemScheme)
    }
    @Environment(\.colorScheme) private var systemScheme

    @ViewBuilder var page: some View {
        switch model.section {
        case .rules: RulePage()
        case .settings: PreferencesPage(draft: model.config).id(model.data["revision"].int)
        case .links: LinksPage(routes: model.config["routes"]).id(model.data["revision"].int)
        default: HistoryPage()
        }
    }
}

struct Brand: View {
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 11).fill(
                LinearGradient(
                    colors: [Ink.solid, Color(red: 0, green: 0.56, blue: 0.43)],
                    startPoint: .bottomLeading, endPoint: .topTrailing))
            Image(systemName: "bubble.left.fill").font(.system(size: 21)).foregroundStyle(.white)
            Image(systemName: "ellipsis").font(.system(size: 12, weight: .bold)).foregroundStyle(Ink.solid).offset(
                y: -1.5)
        }.frame(width: 36, height: 36).accessibilityHidden(true)
    }
}

struct ProfilesPage: View {
    @EnvironmentObject var m: DeskModel
    var body: some View {
        VStack(spacing: 16) {
            Brand().padding(.bottom, 4)
            Text(m.t("选择本地账号", "Choose a workspace")).font(.system(size: 25, weight: .semibold))
            Text(m.t("按账号、实例和登录代次分开读取", "Each account, instance and login stays separate.")).foregroundStyle(Ink.muted)
            ScrollView {
                VStack(spacing: 10) {
                    ForEach(m.profiles, id: \.id) { p in
                        Button {
                            m.run { try await m.choose(p.id) }
                        } label: {
                            HStack(spacing: 14) {
                                Glyph(name: "person.fill", tone: p["synthetic"].bool ? "jade" : "blue")
                                VStack(alignment: .leading, spacing: 4) {
                                    Text(p["instance"].string).font(.system(size: 15, weight: .semibold))
                                    Text("\(p["account"].string) · \(m.t("代次","Generation")) \(p["generation"].int)")
                                        .captionStyle()
                                }
                                Spacer()
                                Text(p["synthetic"].bool ? m.t("演示", "Demo") : m.t("本地", "Local")).captionStyle()
                                Image(systemName: "chevron.right").foregroundStyle(Ink.muted)
                            }.slab().contentShape(Rectangle())
                        }.buttonStyle(.plain).disabled(m.busy)
                    }
                }.padding(1)
            }.frame(width: 416, height: min(370, CGFloat(m.profiles.count) * 84 + 12))
        }
    }
}

private struct Sidebar: View {
    @EnvironmentObject var m: DeskModel
    private let sections: [SectionID] = [
        .rules, .inbox, .recalls, .payments, .groups, .moments, .notices, .log, .links,
    ]
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                Brand()
                VStack(alignment: .leading, spacing: 2) {
                    Text(m.draftAppearance == .null ? m.data["menu"].string : m.previewMenu(m.skin)).font(
                        .system(size: 15, weight: .bold)
                    ).lineLimit(1)
                    Text(m.t("本地工作台", "Local workspace")).captionStyle()
                }
            }.padding(.horizontal, 18).frame(height: 76)
            Button {
                m.panel = .profiles
            } label: {
                HStack(spacing: 9) {
                    Avatar(id: m.data["actor"].string, size: 30)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(m.data["name"].string).fontWeight(.medium).lineLimit(1)
                        Text(m.profile["instance"].string + " · " + String(m.profile["generation"].int)).captionStyle()
                            .lineLimit(1)
                    }
                    Spacer(minLength: 2)
                    Image(systemName: "chevron.up.chevron.down").font(.caption).foregroundStyle(Ink.muted)
                }.slab(Ink.paper, padding: 10)
            }.buttonStyle(.plain).fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, 12).accessibilityLabel(m.t("切换账号", "Switch workspace")).accessibilityValue(
                    m.data["name"].string + " · " + m.profile["instance"].string)
            ScrollView(showsIndicators: false) {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(sections) { tab in
                        row(tab.name(m.zh), icon: tab.icon, on: tab == m.section, count: m.count(tab)) {
                            m.switchSection(tab)
                        }
                    }
                    if !m.skin["navigation"].items.isEmpty {
                        DividerLine().padding(.horizontal, 9).padding(.vertical, 8)
                        Text(m.t("发现", "Discover")).font(.system(size: 11, weight: .semibold)).foregroundStyle(
                            Ink.muted
                        )
                        .padding(.horizontal, 12).padding(.bottom, 3)
                        ForEach(m.skin["navigation"].strings, id: \.self) { key in
                            row(
                                m.label(key),
                                icon: [
                                    "search": "magnifyingglass", "games": "gamecontroller",
                                    "programs": "square.grid.2x2", "channels": "play.rectangle",
                                ][key] ?? "square", on: false
                            ) { m.navigate(key) }
                        }
                    }
                }.padding(.horizontal, 12).padding(.vertical, 16)
            }
            DividerLine().padding(.horizontal, 16)
            row(SectionID.settings.name(m.zh), icon: "gearshape", on: m.section == .settings) {
                m.switchSection(.settings)
            }
            .padding(12)
        }
    }
    func row(_ text: String, icon: String, on: Bool, count: Int = 0, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: icon).frame(width: 18).font(.system(size: 14, weight: .medium))
                Text(text).font(.system(size: 13, weight: on ? .semibold : .regular))
                Spacer()
                if count > 0 { Text(String(count)).font(.system(size: 11, weight: .medium)).monospacedDigit() }
            }.foregroundStyle(on ? Ink.accent : Ink.main).padding(.horizontal, 11).frame(height: 34)
                .background(on ? Ink.selected : Color.clear, in: RoundedRectangle(cornerRadius: 8))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(on ? .isSelected : [])
    }
}

private struct Toolbar: View {
    @EnvironmentObject var m: DeskModel
    var body: some View {
        HStack(spacing: 12) {
            Text(m.section.name(m.zh)).font(.system(size: 23, weight: .semibold)).accessibilityAddTraits(.isHeader)
            if m.section == .rules {
                Text(
                    m.t(
                        "\(m.rows.filter{$0["enabled"].bool}.count) 条已启用",
                        "\(m.rows.filter{$0["enabled"].bool}.count) active")
                ).captionStyle()
            }
            Spacer()
            Chip(m.demo ? m.t("离线演示", "Offline demo") : m.t("本地副本", "Local copy"), "jade", icon: "lock.shield")
            HStack(spacing: 1) {
                if m.demo {
                    IconButton("sparkles", m.t("演示导览", "Demo guide")) { m.openGuide() }
                }
                if m.maintenanceOptions != .null {
                    IconButton(
                        m.startup["state"] == "warning" ? "exclamationmark.circle" : "info.circle",
                        m.t("关于与维护", "About and maintenance")
                    ) {
                        m.showMaintenance()
                    }
                }
                IconButton("arrow.clockwise", m.t("刷新", "Refresh")) { m.run { try await m.refresh() } }
                IconButton("lock", m.t("锁定视图", "Lock view")) { m.lock() }
            }
            if m.section == .rules {
                Button {
                    m.panel = .rule(.null, .null)
                } label: {
                    Label(m.label("create"), systemImage: "plus")
                }
                .buttonStyle(ActionStyle(primary: true)).keyboardShortcut("n", modifiers: .command)
            } else if m.demo && [.inbox, .payments, .recalls, .notices, .log].contains(m.section) {
                Button(m.t("载入示例", "Load samples")) {
                    m.run {
                        let result = try await m.request("examples")
                        try await m.refresh()
                        m.message(m.t("新增 \(result["new"].int) 条本地观察", "Added \(result["new"].int) observations"))
                    }
                }.buttonStyle(ActionStyle())
            }
        }.padding(.horizontal, 24).frame(height: 76)
    }
}
