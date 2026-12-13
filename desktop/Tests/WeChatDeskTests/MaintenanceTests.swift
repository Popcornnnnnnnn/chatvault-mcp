// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import CoreGraphics
import XCTest

@testable import WeChatDesk

private actor MaintenanceChannel: Channel {
    private var requests: [Value] = []
    private var allowed = true
    private var late: CheckedContinuation<Value, Never>?
    let version: String
    let incomplete: Bool
    let delay: Bool

    init(version: String = DeskBuild.version, incomplete: Bool = false, delay: Bool = false) {
        self.version = version
        self.incomplete = incomplete
        self.delay = delay
    }
    func allow(_ value: Bool) { allowed = value }
    func sent(_ op: String) -> [Value] { requests.filter { $0["op"].string == op } }
    func resume() {
        late?.resume(returning: preview)
        late = nil
    }
    private var preview: Value {
        let stamp = Int(Date.now.timeIntervalSince1970)
        return [
            "state": "previewed",
            "plan": [
                "kind": "release", "files": 1, "bytes": 150, "created": .number(stamp),
                "expires_at": .number(stamp + 120), "fingerprint": .text(String(repeating: "c", count: 64)),
            ],
        ]
    }
    func send(_ request: Value) async throws -> Value {
        requests.append(request)
        let profile: Value = [
            "id": "demo", "instance": "example", "generation": 3, "account": "example", "synthetic": true,
        ]
        switch request["op"] {
        case "profiles":
            return [
                "maintenance": [
                    "protocol": .text(DeskBuild.wire), "version": .text(version), "can_check": false,
                    "verification": false,
                ], "profiles": [profile],
            ]
        case "startup":
            let checks: Value = [
                ["id": "python", "code": "ok"], ["id": "package", "code": "ok"], ["id": "search", "code": "ok"],
                ["id": "workspace", "code": allowed ? "ok" : "disabled"],
            ]
            return [
                "state": allowed ? "ready" : "blocked", "schema": "wechat.maintenance.v1",
                "about": ["version": .text(version), "desktop_protocol": 1], "checks": incomplete ? [] : checks,
                "external_dispatch": false, "native_verified": false, "network_used": false, "client_accessed": false,
            ]
        case "dashboard":
            return [
                "account": profile["account"], "login": profile, "view_stamp": .text(String(repeating: "1", count: 64)),
                "synthetic": true,
            ]
        case "maintenance_state":
            return ["state": "ok", "items": [["kind": "release", "state": "ready", "bytes": 150, "files": 1]]]
        case "maintenance_preview":
            if delay { return await withCheckedContinuation { late = $0 } }
            return preview
        case "maintenance_clear": return ["state": "cleared", "kind": "release", "files": 1, "bytes": 150]
        default: throw DeskFailure(code: "unexpected_operation")
        }
    }
}

final class MaintenanceTests: XCTestCase {
    @MainActor func testOffscreenRejectsUniformImage() throws {
        let context = try XCTUnwrap(
            CGContext(
                data: nil, width: 160, height: 100, bitsPerComponent: 8, bytesPerRow: 160,
                space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue))
        context.setFillColor(gray: 1, alpha: 1)
        context.fill(CGRect(x: 0, y: 0, width: 160, height: 100))
        XCTAssertFalse(Verification.hasContrast(try XCTUnwrap(context.makeImage())))
        context.setFillColor(gray: 0.25, alpha: 1)
        context.fill(CGRect(x: 0, y: 0, width: 80, height: 100))
        XCTAssertTrue(Verification.hasContrast(try XCTUnwrap(context.makeImage())))
    }

    @MainActor private func settle(_ model: DeskModel) async throws {
        for _ in 0..<500 where model.busy { try await Task.sleep(nanoseconds: 1_000_000) }
        XCTAssertFalse(model.busy)
        XCTAssertEqual(model.error, "")
    }

    @MainActor func testVersionMismatchAndMissingChecksPreventDashboard() async throws {
        let skew = MaintenanceChannel(version: "1.2.3")
        let model = DeskModel(channel: skew)
        try await model.start()
        XCTAssertTrue(model.servicePanel)
        XCTAssertEqual(model.startup["state"], "blocked")
        XCTAssertEqual(model.startup["checks"].items.last?["code"], "version_mismatch")
        let denied = await skew.sent("dashboard")
        XCTAssertTrue(denied.isEmpty)
        let incomplete = MaintenanceChannel(incomplete: true)
        do {
            try await DeskModel(channel: incomplete).start()
            XCTFail("Incomplete checks admitted")
        } catch let error as DeskFailure {
            XCTAssertEqual(error.code, "invalid_profile")
        }
        let missing = await incomplete.sent("dashboard")
        XCTAssertTrue(missing.isEmpty)
    }

    @MainActor func testStartupRetryAndRevocationScrubVisibleData() async throws {
        let pipe = MaintenanceChannel()
        await pipe.allow(false)
        let model = DeskModel(channel: pipe)
        try await model.start()
        XCTAssertTrue(model.servicePanel)
        XCTAssertEqual(model.data, .null)
        await pipe.allow(true)
        try await model.choose(model.selected)
        XCTAssertFalse(model.modal)
        XCTAssertEqual(model.data["login"]["generation"], 3)
        await pipe.allow(false)
        model.showMaintenance()
        try await settle(model)
        XCTAssertTrue(model.servicePanel)
        XCTAssertEqual(model.startup["state"], "blocked")
        XCTAssertEqual(model.data, .null)
        XCTAssertEqual(model.maintenanceState, .null)
    }

    @MainActor func testReviewMustMatchAndCannotRepeatOrRefreshOnline() async throws {
        let pipe = MaintenanceChannel()
        let model = DeskModel(channel: pipe)
        try await model.start()
        model.showMaintenance()
        try await settle(model)
        model.checkRelease()
        model.inspectCache("release")
        try await settle(model)
        let preview = model.cachePlan
        XCTAssertEqual(preview["files"], 1)
        var changed = preview
        changed["bytes"] = 100
        model.clearCache(changed)
        let blocked = await pipe.sent("maintenance_clear")
        XCTAssertTrue(blocked.isEmpty)
        model.clearCache(preview)
        try await settle(model)
        model.clearCache(preview)
        let calls = await pipe.sent("maintenance_clear")
        XCTAssertEqual(calls.count, 1)
        XCTAssertEqual(calls.first?["args"]["approved"], true)
        XCTAssertEqual(calls.first?["view"], model.data["view_stamp"])
        let refresh = await pipe.sent("maintenance_refresh")
        XCTAssertTrue(refresh.isEmpty)
        XCTAssertEqual(model.cachePlan, .null)
    }

    @MainActor func testLateCachePreviewCannotSurviveLock() async throws {
        let pipe = MaintenanceChannel(delay: true)
        let model = DeskModel(channel: pipe)
        try await model.start()
        model.showMaintenance()
        try await settle(model)
        model.inspectCache("release")
        for _ in 0..<500 {
            if await !pipe.sent("maintenance_preview").isEmpty { break }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        let calls = await pipe.sent("maintenance_preview")
        XCTAssertEqual(calls.count, 1)
        model.lock()
        await pipe.resume()
        try await settle(model)
        XCTAssertFalse(model.modal)
        XCTAssertEqual(model.cachePlan, .null)
        XCTAssertEqual(model.maintenanceState, .null)
        XCTAssertEqual(model.startup, .null)
    }
}
