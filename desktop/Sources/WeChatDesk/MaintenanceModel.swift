// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Foundation

extension DeskModel {
    func preflight() async throws -> Value {
        guard maintenanceOptions["protocol"].string == DeskBuild.wire else {
            throw DeskFailure(code: "unsupported_protocol")
        }
        var report = try await request("startup")
        let checks = report["checks"].items
        let failures = checks.filter { $0["code"] != "ok" }
        let expected: Value =
            failures.isEmpty ? "ready" : (failures.allSatisfy { $0.id == "package" } ? "warning" : "blocked")
        guard report["schema"] == "wechat.maintenance.v1",
            report["state"] == expected, checks.count == 4,
            Set(checks.map(\.id)) == ["python", "package", "search", "workspace"],
            checks.allSatisfy({ !$0["code"].string.isEmpty }),
            report["native_verified"] == false, report["network_used"] == false,
            report["external_dispatch"] == false, report["client_accessed"] == false,
            report["about"]["version"] == maintenanceOptions["version"],
            report["about"]["desktop_protocol"] == .number(Int(DeskBuild.wire) ?? -1)
        else {
            throw DeskFailure(code: "invalid_profile")
        }
        let matches = report["about"]["version"].string == DeskBuild.version
        report["checks"].add(["id": "desktop", "code": matches ? "ok" : "version_mismatch"])
        if !matches { report["state"] = "blocked" }
        return report
    }

    func closeMaintenance() {
        servicePanel = false
        serviceTab = .about
        cachePlan = .null
        maintenanceState = .null
    }

    func showMaintenance() {
        guard !busy, !locked, !modal, maintenanceOptions != .null, !selected.isEmpty else { return }
        revealed = .null
        closeReader?()
        servicePanel = true
        if data != .null { run { try await self.loadMaintenance() } }
    }

    func loadMaintenance() async throws {
        cachePlan = .null
        let current = try await preflight()
        if current["state"] == "blocked" {
            clearPrivateState()
            startup = current
            servicePanel = true
            return
        }
        startup = current
        maintenanceState = try await request("maintenance_state")
    }

    func inspectCache(_ kind: String) {
        guard !busy, servicePanel, !locked, data != .null, cachePlan == .null, !maintenanceOptions["verification"].bool,
            ["vision", "release"].contains(kind),
            maintenanceState["items"].items.contains(where: { $0["kind"].string == kind && $0["state"] == "ready" })
        else { return }
        run {
            let response = try await self.request("maintenance_preview", ["kind": .text(kind)])
            let plan = response["plan"]
            guard self.servicePanel else { return }
            guard response["state"] == "previewed", plan["kind"].string == kind,
                plan["files"].int == (kind == "release" ? 1 : 2), plan["bytes"].int > 0,
                plan["fingerprint"].string.count == 64, plan["created"].int > 0,
                plan["expires_at"].int > plan["created"].int,
                plan["expires_at"].int - plan["created"].int <= 120
            else {
                throw DeskFailure(code: "invalid_plan")
            }
            self.cachePlan = response["plan"]
        }
    }

    func clearCache(_ plan: Value) {
        let now = Int(Date.now.timeIntervalSince1970)
        guard servicePanel, !busy, !locked, data != .null, !maintenanceOptions["verification"].bool,
            plan == cachePlan, plan != .null, plan["created"].int <= now, now < plan["expires_at"].int
        else { return }
        cachePlan = .null
        run {
            let reply = try await self.request("maintenance_clear", ["plan": plan, "approved": true])
            guard reply["state"] == "cleared", reply["kind"] == plan["kind"],
                reply["files"] == plan["files"], reply["bytes"] == plan["bytes"]
            else {
                throw DeskFailure(code: "cleanup_incomplete")
            }
            self.maintenanceState = reply
            self.message(self.t("已清理核对过的缓存", "Reviewed cache cleared"))
        }
    }
    func checkRelease() {
        guard maintenanceOptions["can_check"].bool, servicePanel, !locked, data != .null, cachePlan == .null,
            !maintenanceOptions["verification"].bool
        else { return }
        run {
            self.maintenanceState = try await self.request("maintenance_refresh", ["approved": true])
        }
    }
}
