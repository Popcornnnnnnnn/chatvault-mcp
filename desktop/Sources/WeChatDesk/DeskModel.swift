// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import AppKit
import SwiftUI

enum SectionID: String, CaseIterable, Identifiable {
    case rules, inbox, recalls, payments, groups, moments, notices, log, links, settings
    var id: String { rawValue }
    var icon: String {
        switch self {
        case .rules: return "slider.horizontal.3"
        case .inbox: return "bubble.left.and.bubble.right"
        case .recalls: return "arrow.uturn.backward.circle"
        case .payments: return "wallet.pass"
        case .groups: return "person.2"
        case .moments: return "circle.hexagongrid"
        case .notices: return "bell"
        case .log: return "list.bullet.rectangle"
        case .links: return "link"
        case .settings: return "gearshape"
        }
    }
    func name(_ zh: Bool) -> String {
        let names: [SectionID: (String, String)] = [
            .rules: ("回复规则", "Reply rules"), .inbox: ("消息", "Messages"), .recalls: ("撤回记录", "Recalls"),
            .payments: ("收款记录", "Payments"), .groups: ("群成员", "Groups"), .moments: ("朋友圈", "Moments"),
            .notices: ("提醒", "Alerts"), .log: ("决策记录", "Decisions"), .links: ("链接处理", "Link routing"),
            .settings: ("偏好设置", "Settings"),
        ]
        return (zh ? names[self]?.0 : names[self]?.1) ?? rawValue
    }
}

enum Panel {
    case movie(PreviewMovie)
    case profiles
    case rule(Value, Value)
    case assign(Value)
    case copy(Value, String)
    case receipt(Value)
    case profile(Value)
    case relay(Value, String)
    case navigation(String)
}

@MainActor
final class DeskModel: ObservableObject {
    let channel: any Channel
    @Published var profiles: [Value] = []
    @Published var selected = ""
    @Published var data = Value.null
    @Published var section = SectionID.rules
    @Published var focusedRule = ""
    @Published var panel: Panel?
    @Published var reviewing: Value?
    @Published var maintenanceOptions = Value.null
    @Published var startup = Value.null
    @Published var servicePanel = false
    @Published var serviceTab = MaintenanceTab.about
    @Published var maintenanceState = Value.null
    @Published var cachePlan = Value.null
    @Published var guideStep: GuideStep?
    var modal: Bool { panel != nil || reviewing != nil || servicePanel }
    @Published var busy = false
    @Published var locked = false
    @Published var error = ""
    @Published var note = ""
    @Published var revealed = Value.null
    @Published var draftAppearance = Value.null
    @Published var languageOverride: Bool?
    @Published var colorOverride: ColorScheme?
    @Published var refreshID = UUID()
    var updateMenu: ((String) -> Void)?
    var closeReader: (() -> Void)?
    var separateReader: ((Value) -> Void)?
    private var session = UUID()
    private var noticeTask: Task<Void, Never>?

    init(channel: any Channel = OwnerPipe()) { self.channel = channel }

    var profile: Value { profiles.first { $0.id == selected } ?? .null }
    var demo: Bool { profile["synthetic"].bool }
    var config: Value { data["settings"] }
    var skin: Value { draftAppearance == .null ? config["appearance"] : draftAppearance }
    var zh: Bool {
        if let forced = languageOverride { return forced }
        switch skin["language"].string {
        case "zh": return true
        case "en": return false
        default:
            let location = Locale.current.region?.identifier
            return location == "CN" || (location == nil && Locale.preferredLanguages.first?.hasPrefix("zh") == true)
        }
    }
    var theme: ColorScheme? {
        if let forced = colorOverride { return forced }
        switch skin["theme"].string {
        case "light": return .light
        case "dark": return .dark
        default: return nil
        }
    }
    var book: Value { config["book"] }
    var rows: [Value] { book["rows"].items }
    var contacts: [Value] { data["contacts"].items }
    var destinations: [Value] { contacts.filter { $0["joined"].bool && ($0["kind"] == "group" || $0["friend"].bool) } }
    var selectedRow: Value { rows.first { $0.id == focusedRule } ?? rows.first ?? .null }
    func recipe(_ row: Value) -> Value { book["recipes"][row["recipe"].string] }
    func title(_ row: Value) -> String {
        let value = recipe(row)["title"].string
        return zh && demo
            ? (["Launch checklist": "发布清单", "Project updates": "项目进度", "Quick hello": "日常问候"][value] ?? value) : value
    }
    func t(_ cn: String, _ en: String) -> String { zh ? cn : en }
    func name(_ id: String) -> String {
        if id == data["actor"].string { return data["name"].string.isEmpty ? id : data["name"].string }
        let label = contacts.first { $0.id == id }?["display"].string ?? ""
        return label.isEmpty ? id : label
    }
    func peerNames(_ row: Value) -> String {
        let names = row["peers"].strings.map(name)
        return names.isEmpty ? label(row["scope"].string) : names.joined(separator: " · ")
    }
    func count(_ tab: SectionID) -> Int {
        switch tab {
        case .inbox, .recalls, .notices: return data[tab.rawValue].items.count
        default: return 0
        }
    }

    func message(_ text: String) {
        note = text
        noticeTask?.cancel()
        noticeTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 3_500_000_000)
            if !Task.isCancelled { self?.note = "" }
        }
    }

    func clearPrivateState() {
        session = UUID()
        closeMaintenance()
        startup = .null
        closeReader?()
        panel = nil
        reviewing = nil
        draftAppearance = .null
        revealed = .null
        data = .null
        error = ""
        note = ""
        focusedRule = ""
        guideStep = nil
        updateMenu?("ChatVault MCP")
        refreshID = UUID()
    }

    func dismissPanel() { panel = nil }
    func cancelReview() { reviewing = nil }

    func lock() {
        locked = true
        clearPrivateState()
    }

    func switchSection(_ tab: SectionID) {
        dismissGuide()
        draftAppearance = .null
        closeReader?()
        revealed = .null
        panel = nil
        reviewing = nil
        section = tab
        note = ""
        error = ""
    }

    func request(_ op: String, _ args: Value = [:]) async throws -> Value {
        let epoch = session
        guard !locked, !selected.isEmpty else { throw DeskFailure(code: "profile_required") }
        var message: Value = ["op": .text(op), "profile": .text(selected), "args": args]
        if op != "dashboard" && op != "startup" {
            guard !data["view_stamp"].string.isEmpty else { throw DeskFailure(code: "view_required") }
            message["view"] = data["view_stamp"]
        }
        let reply: Value
        do { reply = try await channel.send(message) } catch {
            guard epoch == session, !locked else { throw CancellationError() }
            throw error
        }
        guard epoch == session, !locked else { throw CancellationError() }
        return reply
    }

    func checkAccess() async {
        guard !locked, !busy, data != .null else { return }
        do {
            let answer = try await request("status")
            guard answer["account"] == profile["account"], answer["revision"] == data["revision"] else {
                throw DeskFailure(code: "view_changed")
            }
        } catch is CancellationError { return } catch {
            lock()
            self.error = (error as? DeskFailure)?.code ?? "connection_lost"
        }
    }

    func start() async throws {
        let epoch = session
        let list = try await channel.send(["op": "profiles"])
        guard epoch == session else { throw CancellationError() }
        let entries = list["profiles"].items
        guard (1...8).contains(entries.count), Set(entries.map(\.id)).count == entries.count,
            entries.allSatisfy({
                !$0.id.isEmpty && !$0["account"].string.isEmpty && !$0["instance"].string.isEmpty
                    && $0["generation"].int > 0
            })
        else { throw DeskFailure(code: "invalid_profiles") }
        maintenanceOptions = list["maintenance"]
        profiles = entries
        locked = false
        if profiles.count == 1 { try await choose(profiles[0].id) }
    }

    func choose(_ id: String) async throws {
        guard profiles.contains(where: { $0.id == id }) else { throw DeskFailure(code: "profile_required") }
        clearPrivateState()
        selected = id
        locked = false
        section = .rules
        if maintenanceOptions != .null {
            startup = try await preflight()
            if startup["state"] == "blocked" {
                servicePanel = true
                return
            }
        }
        try await refresh()
        guideStep = demo ? .overview : nil
    }

    func refresh() async throws {
        revealed = .null
        let answer = try await request("dashboard")
        guard answer["view_stamp"].string.count == 64, answer["login"]["instance"] == profile["instance"],
            answer["login"]["generation"] == profile["generation"],
            answer["account"] == profile["account"], answer["synthetic"] == profile["synthetic"]
        else { throw DeskFailure(code: "wrong_login") }
        if data != .null && data["view_stamp"] != answer["view_stamp"] {
            panel = nil
            reviewing = nil
            closeMaintenance()
            draftAppearance = .null
            closeReader?()
        }
        data = answer
        focusedRule = selectedRow.id
        updateMenu?(answer["menu"].string)
        refreshID = UUID()
    }

    func run(_ block: @escaping @MainActor () async throws -> Void) {
        guard !busy else { return }
        busy = true
        error = ""
        let epoch = session
        Task {
            defer { busy = false }
            guard epoch == session else { return }
            do { try await block() } catch is CancellationError { return } catch {
                let code = (error as? DeskFailure)?.code ?? "connection_lost"
                if [
                    "disabled", "permission_denied", "scope_changed", "profile_unavailable", "actor_unavailable",
                    "wrong_login", "connection_lost", "view_changed", "view_required", "stale_registration",
                    "companion_unavailable", "stale_login", "policy_changed", "invalid_profile",
                    "no_eligible_instance", "invalid_or_unavailable", "snapshot_changed",
                ].contains(code) {
                    clearPrivateState()
                }
                self.error = code
            }
        }
    }

    func review(_ change: Value) {
        let intent: Value = ["key": .text(UUID().uuidString), "revision": data["revision"], "change": change]
        run {
            let review = try await self.request("review", ["intent": intent])
            self.reviewing = review
        }
    }

    func confirm(_ preview: Value) {
        guard reviewing == preview, preview["plan"]["actor"] == data["actor"], preview["plan"]["login"] == data["login"]
        else {
            error = "stale_preview"
            return
        }
        run {
            let result = try await self.request(
                "confirm",
                [
                    "intent": preview["intent"],
                    "approval": ["approved": true, "confirmation": preview["confirmation"]],
                ])
            self.panel = nil
            self.reviewing = nil
            self.draftAppearance = .null
            try await self.refresh()
            if let op = result.fields["operation_id"] {
                self.panel = .receipt(try await self.request("receipt", ["operation_id": op]))
            } else {
                self.message(self.t("已保存到此账号", "Saved for this account"))
            }
        }
    }

    func showProfile(_ id: String) {
        run { self.panel = .profile(try await self.request("profile", ["contact_id": .text(id)])) }
    }

    func showReceipt(_ id: String) {
        run { self.panel = .receipt(try await self.request("receipt", ["operation_id": .text(id)])) }
    }

    func operation(_ op: Value) {
        run {
            let result: Value
            if op["state"] == "unknown" {
                result = try await self.request("get", ["operation_id": op["operation_id"], "reconcile": true])
            } else {
                result = try await self.request("advance", ["operation_id": op["operation_id"], "steps": 1])
            }
            try await self.refresh()
            self.panel = .receipt(result)
        }
    }

    func navigate(_ id: String) { panel = .navigation(id) }

}
