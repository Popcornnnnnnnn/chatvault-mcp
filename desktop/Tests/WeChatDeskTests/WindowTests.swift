// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import XCTest

@testable import WeChatDesk

private actor TestChannel: Channel {
    private var calls = [Value]()
    private var unavailable = false
    private var mismatch = false
    private var delayed: CheckedContinuation<Value, Never>?
    private var revision = 1

    func count(_ op: String) -> Int { calls.filter { $0["op"].string == op }.count }
    func last(_ op: String) -> Value { calls.last { $0["op"].string == op } ?? .null }
    func revoke() { unavailable = true }
    func breakLogin() { mismatch = true }
    func resolve() {
        delayed?.resume(returning: ["amount_minor": 500])
        delayed = nil
    }
    func send(_ request: Value) async throws -> Value {
        calls.append(request)
        if unavailable { throw DeskFailure(code: "permission_denied") }
        let profile = request["profile"]
        let login: Value = ["instance": profile, "generation": mismatch ? 2 : 1]
        let settings: Value = ["appearance": ["language": "zh", "theme": "light"], "book": ["rows": []]]
        let entries: [Value] = ["one", "two"].map { key in
            ["id": .text(key), "account": .text(key), "instance": .text(key), "generation": 1, "synthetic": true]
        }
        switch request["op"] {
        case "profiles": return ["profiles": .list(entries)]
        case "dashboard":
            return [
                "account": profile, "login": login, "synthetic": true, "settings": settings,
                "view_stamp": .text(String(repeating: profile == "one" ? "1" : "2", count: 64)),
                "revision": .number(revision), "actor": profile,
                "contacts": [
                    ["id": "a", "display": "Same", "joined": true], ["id": "b", "display": "Same", "joined": true],
                    ["id": "c", "display": ""],
                ],
            ]
        case "review":
            return [
                "intent": request["args"]["intent"], "confirmation": "synthetic",
                "plan": ["login": login, "actor": profile],
            ]
        case "confirm":
            revision += 1
            return ["revision": .number(revision)]
        case "receipt": return ["operation_id": "desk-a", "state": "queued"]
        case "get": return ["operation_id": "desk-a", "state": "unknown"]
        case "reveal": return await withCheckedContinuation { delayed = $0 }
        default: throw DeskFailure(code: "unexpected_operation")
        }
    }
}

final class WindowTests: XCTestCase {
    @MainActor private func ready(_ pipe: TestChannel) async throws -> DeskModel {
        let model = DeskModel(channel: pipe)
        try await model.start()
        XCTAssertEqual(model.profiles.count, 2)
        XCTAssertTrue(model.selected.isEmpty)
        XCTAssertEqual(model.data, .null)
        try await model.choose("one")
        return model
    }

    @MainActor private func settle(_ model: DeskModel) async throws {
        for _ in 0..<100 where model.busy { try await Task.sleep(nanoseconds: 1_000_000) }
        XCTAssertFalse(model.busy)
        XCTAssertEqual(model.error, "")
    }

    @MainActor func testReviewBeforeMutation() async throws {
        let pipe = TestChannel()
        let model = try await ready(pipe)
        let change: Value = ["kind": "enable", "row": "a", "enabled": true]
        model.review(change)
        try await settle(model)
        let calls = await pipe.count("confirm")
        XCTAssertEqual(calls, 0)
        let review = try XCTUnwrap(model.reviewing)
        XCTAssertEqual(review["intent"]["change"], change)
        model.confirm(review)
        try await settle(model)
        let call = await pipe.last("confirm")
        XCTAssertEqual(call["args"]["intent"], review["intent"])
        XCTAssertEqual(call["args"]["approval"]["approved"], true)
        XCTAssertEqual(call["view"], model.data["view_stamp"])
        XCTAssertEqual(model.data["revision"], 2)
        XCTAssertFalse(model.modal)
    }

    @MainActor func testInFlightReplyCannotRepopulateAnotherWorkspace() async throws {
        let pipe = TestChannel()
        let model = try await ready(pipe)
        model.panel = .profiles
        let late = Task { try await model.request("reveal") }
        for _ in 0..<100 {
            if await pipe.count("reveal") > 0 { break }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        try await model.choose("two")
        await pipe.resolve()
        do {
            _ = try await late.value
            XCTFail("Stale response")
        } catch is CancellationError {}
        XCTAssertFalse(model.modal)
        XCTAssertEqual(model.data["account"], "two")
        XCTAssertEqual(model.revealed, .null)
        XCTAssertEqual(model.name("c"), "c")
        XCTAssertEqual(model.name("two"), "two")
        XCTAssertEqual(Set(model.contacts.map(\.id)), Set(["a", "b", "c"]))
    }

    @MainActor func testRevocationScrubsAllSensitiveViews() async throws {
        let pipe = TestChannel()
        let model = try await ready(pipe)
        model.reviewing = ["intent": [:]]
        model.panel = .profile(["id": "a"])
        model.revealed = ["amount_minor": 1234]
        model.draftAppearance = ["theme": "dark"]
        var closed = false
        model.closeReader = { closed = true }
        await pipe.revoke()
        await model.checkAccess()
        XCTAssertTrue(closed && model.locked && !model.modal)
        XCTAssertEqual(model.revealed, .null)
        XCTAssertEqual(model.data, .null)
        XCTAssertEqual(model.draftAppearance, .null)
        XCTAssertEqual(model.error, "permission_denied")
    }

    @MainActor func testWrongGenerationIsRejectedBeforeDisplay() async throws {
        let pipe = TestChannel()
        let model = try await ready(pipe)
        await pipe.breakLogin()
        do {
            try await model.choose("two")
            XCTFail("Login mismatch")
        } catch let failure as DeskFailure { XCTAssertEqual(failure.code, "wrong_login") }
        XCTAssertEqual(model.data, .null)
    }

    @MainActor func testUnknownOnlyReconciles() async throws {
        let pipe = TestChannel()
        let model = try await ready(pipe)
        model.operation(["operation_id": "desk-a", "state": "unknown"])
        try await settle(model)
        let check = await pipe.last("get")
        let attempts = await pipe.count("advance")
        XCTAssertEqual(attempts, 0)
        XCTAssertEqual(check["args"]["reconcile"], true)
    }
}
