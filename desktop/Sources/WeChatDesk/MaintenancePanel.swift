// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

enum MaintenanceTab: String, CaseIterable {
    case about, checks, caches
}

struct MaintenancePanel: View {
    @EnvironmentObject var m: DeskModel
    @State private var checkOnline = false
    var body: some View {
        Dialog(title: m.t("关于与维护", "About and maintenance"), close: m.closeMaintenance) {
            HStack(spacing: 14) {
                Brand()
                VStack(alignment: .leading, spacing: 3) {
                    Text("WeChat MCP").font(.system(size: 19, weight: .semibold))
                    Text(m.t("桌面工作台", "Desktop workspace") + " · " + DeskBuild.version).captionStyle()
                }
                Spacer()
                if m.startup != .null {
                    let state = m.startup["state"].string
                    Chip(
                        m.healthLabel(state), m.healthTone(state),
                        icon: state == "ready" ? "checkmark.circle" : "exclamationmark.triangle")
                }
            }
            if m.data == .null {
                StartupChecks()
                HStack {
                    Button(m.t("返回账号选择", "Choose workspace"), action: m.closeMaintenance).buttonStyle(ActionStyle())
                    Spacer()
                    Button(m.t("重试", "Retry")) {
                        m.run { try await m.choose(m.selected) }
                    }.buttonStyle(ActionStyle(primary: true))
                }
            } else if m.cachePlan != .null {
                CleanupReview(plan: m.cachePlan)
            } else {
                Picker(m.t("维护选项", "Maintenance options"), selection: $m.serviceTab) {
                    Text(m.t("关于与更新", "About and updates")).tag(MaintenanceTab.about)
                    Text(m.t("启动诊断", "Startup checks")).tag(MaintenanceTab.checks)
                    Text(m.t("清理缓存", "Cache cleanup")).tag(MaintenanceTab.caches)
                }.labelsHidden().pickerStyle(.segmented).frame(maxWidth: .infinity)
                if m.maintenanceState == .null && m.busy {
                    ProgressView().frame(maxWidth: .infinity)
                } else {
                    switch m.serviceTab {
                    case .about: AboutView(confirming: $checkOnline)
                    case .checks: StartupChecks()
                    case .caches: CacheList()
                    }
                }
                DividerLine()
                HStack {
                    Text(m.t("仅维护 WeChat MCP，不修改微信。", "Applies only to WeChat MCP. WeChat stays untouched."))
                        .captionStyle()
                    Spacer()
                    Button(m.t("重新检查本地状态", "Recheck locally")) {
                        checkOnline = false
                        m.run { try await m.loadMaintenance() }
                    }.buttonStyle(ActionStyle())
                }
            }
        }
    }
}

private struct AboutView: View {
    @EnvironmentObject var m: DeskModel
    @Binding var confirming: Bool
    var info: Value { m.startup["about"] }
    var result: Value { m.maintenanceState["release"] }
    var body: some View {
        VStack(alignment: .leading, spacing: 11) {
            row(m.t("运行版本", "Running version"), info["version"].string)
            let installed = info["installed_version"].string
            row(m.t("安装元数据", "Package metadata"), installed.isEmpty ? m.t("未找到", "Unavailable") : installed)
            row(
                m.t("运行环境", "Runtime"),
                "macOS " + info["system_version"].string + " · " + info["architecture"].string + " · Python "
                    + info["python"].string)
            row(
                m.t("组件协议", "Component protocols"),
                "Companion \(info["companion_protocol"].int) · Desktop \(info["desktop_protocol"].int)")
            row(m.t("许可协议", "License"), info["license"].string)
            row(m.t("项目", "Project"), info["repository"].string)
        }.slab(Ink.wash)
        if m.startup["state"] == "warning" {
            Label(
                m.t("安装元数据与运行代码不一致，详情见启动诊断。", "Package metadata differs from the running code. See Startup checks."),
                systemImage: "exclamationmark.circle"
            ).captionStyle()
        }
        HStack {
            RowTitle(m.t("项目版本检查", "Project release check"))
            if !result["latest"].string.isEmpty { Text("v" + result["latest"].string).fontWeight(.semibold) }
        }
        Text(m.releaseLabel(result["state"].string)).fixedSize(horizontal: false, vertical: true)
        if result["checked_at"] != .null {
            let date = Date(timeIntervalSince1970: Double(result["checked_at"].int))
            let origin = result["source"] == "github" ? "GitHub" : m.t("本地缓存", "Local cache")
            Text(origin + " · " + date.formatted(date: .abbreviated, time: .shortened)).captionStyle()
        }
        if result["source"] == "github" && result["cached"] == false {
            Text(m.t("本次结果未能保存。请检查本地缓存权限。", "This result could not be saved. Check local cache access.")).captionStyle()
        }
        if m.maintenanceOptions["can_check"].bool {
            if confirming {
                Text(
                    m.t(
                        "仅向 api.github.com 查询一次公开版本信息。不会附带账号、聊天或凭据，也不会安装软件。",
                        "Ask api.github.com for public release metadata once. No account, chat or credentials are included. Nothing is installed."
                    )
                )
                .captionStyle().fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button(m.t("取消", "Cancel")) { confirming = false }.buttonStyle(ActionStyle())
                    Button(m.t("确认检查", "Confirm check")) {
                        confirming = false
                        m.checkRelease()
                    }.buttonStyle(ActionStyle(primary: true))
                }
            } else {
                Button(m.t("通过 GitHub 检查", "Check on GitHub")) { confirming = true }.buttonStyle(ActionStyle())
            }
        } else {
            Label(m.t("离线模式。仅显示本地信息。", "Offline mode. Only local information is shown."), systemImage: "wifi.slash")
                .captionStyle()
        }
    }
    func row(_ label: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label).captionStyle()
            Spacer()
            Text(value).textSelection(.enabled).multilineTextAlignment(.trailing)
        }.accessibilityElement(children: .combine)
    }
}

private struct StartupChecks: View {
    @EnvironmentObject var m: DeskModel
    var body: some View {
        let checks = m.startup["checks"].items
        VStack(spacing: 0) {
            ForEach(checks, id: \.id) { check in
                let code = check["code"].string
                HStack(spacing: 10) {
                    Glyph(
                        name: code == "ok" ? "checkmark" : "exclamationmark", tone: code == "ok" ? "jade" : "amber",
                        size: 28)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(m.checkName(check.id)).fontWeight(.medium)
                        if code != "ok" {
                            Text(m.advice(code, check.id)).captionStyle().fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    Spacer()
                    if code == "ok" {
                        Chip(m.t("通过", "Passed"), "jade")
                    } else {
                        Text(code).font(.system(.caption, design: .monospaced)).foregroundStyle(Ink.tone("amber"))
                    }
                }.padding(.vertical, 8).accessibilityElement(children: .combine)
                if check.id != checks.last?.id { DividerLine() }
            }
        }.slab(Ink.wash, padding: 12)
        Text(
            m.t(
                "只检查本项目与所选工作区的本地登记信息。通过检查不能证明真实微信版本兼容。",
                "Checks the local project and selected registration only. Live WeChat compatibility remains unverified."
            )
        )
        .captionStyle().fixedSize(horizontal: false, vertical: true)
    }
}

private struct CacheList: View {
    @EnvironmentObject var m: DeskModel
    var body: some View {
        Text(
            m.t(
                "只清理当前系统用户的两类可重建缓存。不同工作区共用这些文件。",
                "Only two rebuildable caches qualify. They are shared across workspaces for this system user.")
        )
        .fixedSize(horizontal: false, vertical: true)
        if m.maintenanceOptions["verification"].bool {
            Text(m.t("离屏验证跳过用户缓存。", "Offscreen checks skip user caches.")).captionStyle()
        }
        ForEach(m.maintenanceState["items"].items, id: \.cacheKind) { item in
            let state = item["state"].string
            HStack(spacing: 12) {
                Glyph(name: item.cacheKind == "vision" ? "text.viewfinder" : "square.and.arrow.down", tone: "blue")
                VStack(alignment: .leading, spacing: 5) {
                    Text(m.cacheName(item.cacheKind)).fontWeight(.semibold)
                    Text(state == "ready" ? m.cacheSize(item) : m.cacheLabel(state)).captionStyle()
                }
                Spacer()
                Button(m.t("核对清理范围", "Review cleanup")) { m.inspectCache(item.cacheKind) }.buttonStyle(ActionStyle())
                    .disabled(state != "ready")
            }.slab(Ink.wash)
        }
        Label(
            m.t(
                "保留消息、回执、媒体、索引、模型、配置和导出文件。",
                "Keeps messages, receipts, media, search indexes, models, settings and exports."),
            systemImage: "lock.shield"
        )
        .captionStyle().fixedSize(horizontal: false, vertical: true)
    }
}

extension Value { fileprivate var cacheKind: String { self["kind"].string } }

private struct CleanupReview: View {
    @EnvironmentObject var m: DeskModel
    let plan: Value
    var body: some View {
        RowTitle(m.t("确认清理", "Confirm cleanup"))
        HStack {
            Text(m.cacheName(plan.cacheKind)).fontWeight(.semibold)
            Spacer()
            Text(m.cacheSize(plan)).monospacedDigit()
        }.slab(Ink.wash)
        Text(
            plan.cacheKind == "vision"
                ? m.t("下次 OCR 可能需要重新编译辅助程序。", "The next OCR run may need to rebuild its helper.")
                : m.t("清理后将不再显示上一次版本检查。", "The previous release check will no longer appear."))
        Text(
            m.t(
                "此操作适用于当前系统用户的所有工作区。文件发生变化时会取消清理。",
                "This applies to all workspaces for this system user. A file change cancels cleanup.")
        ).captionStyle()
        TimelineView(.periodic(from: .now, by: 1)) { time in
            let now = Int(time.date.timeIntervalSince1970)
            let remaining = max(0, plan["expires_at"].int - now)
            HStack {
                Text(m.t("确认剩余 \(remaining) 秒", "Review expires in \(remaining)s")).captionStyle()
                Spacer()
                Button(m.t("取消", "Cancel")) { m.cachePlan = .null }.buttonStyle(ActionStyle())
                Button(m.t("清理这些文件", "Clear reviewed files")) { m.clearCache(plan) }.buttonStyle(
                    ActionStyle(primary: true, danger: true)
                )
                .disabled(remaining == 0 || now < plan["created"].int)
            }
        }
    }
}
