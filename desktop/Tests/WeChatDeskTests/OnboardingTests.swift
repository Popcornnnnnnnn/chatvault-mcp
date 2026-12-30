// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import XCTest

@testable import WeChatDesk

private actor GuideChannel: Channel {
    private var calls = [Value]()

    func total() -> Int { calls.count }

    func send(_ request: Value) async throws -> Value {
        calls.append(request)
        let profile = request["profile"].string
        let synthetic = profile == "demo"
        let settings: Value = [
            "appearance": ["language": "zh", "theme": "light"],
            "book": [
                "rows": [
                    ["id": "launch", "recipe": "launch", "scope": "group", "peers": ["team@chatroom"], "enabled": false]
                ],
                "recipes": ["launch": ["title": "Launch checklist"]],
            ],
        ]
        switch request["op"] {
        case "profiles":
            return [
                "profiles": [
                    ["id": "demo", "account": "demo", "instance": "demo", "generation": 1, "synthetic": true],
                    ["id": "local", "account": "local", "instance": "local", "generation": 1, "synthetic": false],
                ]
            ]
        case "dashboard":
            return [
                "account": .text(profile), "login": ["instance": .text(profile), "generation": 1],
                "synthetic": .flag(synthetic),
                "view_stamp": .text(String(repeating: synthetic ? "1" : "2", count: 64)),
                "revision": 1, "actor": .text(profile), "settings": settings, "contacts": [], "groups": [],
                "inbox": [],
            ]
        case "status":
            return ["account": .text(profile), "revision": 1]
        default:
            throw DeskFailure(code: "unexpected_operation")
        }
    }
}

final class OnboardingTests: XCTestCase {
    @MainActor private func ready(_ pipe: GuideChannel, _ profile: String) async throws -> DeskModel {
        let model = DeskModel(channel: pipe)
        try await model.start()
        try await model.choose(profile)
        return model
    }

    @MainActor func testGuideWalksSyntheticDemoAndReopensWithoutRequests() async throws {
        let pipe = GuideChannel()
        let model = try await ready(pipe, "demo")
        XCTAssertTrue(model.demo)
        XCTAssertEqual(model.guideStep, .overview)
        XCTAssertEqual(model.section, .rules)
        let before = await pipe.total()

        model.languageOverride = true
        for step in GuideStep.allCases {
            XCTAssertFalse(model.guideTitle(step).isEmpty)
            XCTAssertFalse(model.guideBody(step).isEmpty)
            XCTAssertFalse(model.guideAction(step).isEmpty)
            XCTAssertTrue(model.guideProgress(step).contains("共 3 步"))
        }
        XCTAssertTrue(model.guideBody(.overview).contains("微信"))
        XCTAssertTrue(model.guideBody(.overview).contains("不会发送"))
        XCTAssertTrue(model.guideSampleText.contains("清单"))
        XCTAssertTrue(model.guideBody(.messages).contains("载入示例"))
        XCTAssertTrue(model.guideBody(.rule).contains("示例消息"))
        XCTAssertTrue(model.guideBody(.rule).contains("试算本条"))
        model.languageOverride = false
        XCTAssertTrue(model.guideBody(.overview).contains("Weixin"))
        XCTAssertTrue(model.guideBody(.overview).contains("does not connect"))
        XCTAssertTrue(model.guideBody(.messages).contains("Load samples"))
        XCTAssertTrue(model.guideBody(.rule).contains("sample message"))
        XCTAssertTrue(model.guideBody(.rule).contains("Test rule"))
        XCTAssertEqual(model.guideSampleText, "Can you share the release checklist?")

        model.guideAdvance()
        XCTAssertEqual(model.guideStep, .messages)
        XCTAssertEqual(model.section, .inbox)
        model.guideAdvance()
        XCTAssertEqual(model.guideStep, .rule)
        XCTAssertEqual(model.section, .rules)
        XCTAssertEqual(model.focusedRule, "launch")
        model.guideAdvance()
        XCTAssertNil(model.guideStep)
        XCTAssertEqual(model.section, .rules)

        model.openGuide()
        XCTAssertEqual(model.guideStep, .overview)
        model.guideAdvance()
        model.guideBack()
        XCTAssertEqual(model.guideStep, .overview)
        XCTAssertEqual(model.section, .rules)
        model.guideBack()
        XCTAssertEqual(model.guideStep, .overview)
        model.dismissGuide()
        XCTAssertNil(model.guideStep)
        model.openGuide()
        XCTAssertEqual(model.guideStep, .overview)

        model.guideAdvance()
        model.switchSection(.settings)
        XCTAssertNil(model.guideStep)
        model.openGuide()
        model.guideAdvance()
        model.data = ["settings": ["book": ["rows": []]]]
        model.guideAdvance()
        XCTAssertNil(model.guideStep)
        let after = await pipe.total()
        XCTAssertEqual(after, before)
    }

    @MainActor func testGuideIsAbsentForRegisteredWorkspace() async throws {
        let pipe = GuideChannel()
        let model = try await ready(pipe, "local")
        XCTAssertFalse(model.demo)
        XCTAssertNil(model.guideStep)
        model.openGuide()
        XCTAssertNil(model.guideStep)
        model.guideAdvance()
        XCTAssertNil(model.guideStep)
        XCTAssertEqual(model.section, .rules)
    }

    @MainActor func testGuideIsEphemeralAndClearsWithWorkspace() async throws {
        let pipe = GuideChannel()
        let model = try await ready(pipe, "demo")
        model.dismissGuide()
        XCTAssertNil(model.guideStep)
        let fresh = DeskModel(channel: pipe)
        XCTAssertNil(fresh.guideStep)
        fresh.openGuide()
        XCTAssertNil(fresh.guideStep)
        try await fresh.start()
        XCTAssertNil(fresh.guideStep)

        model.lock()
        XCTAssertNil(model.guideStep)
        try await model.choose("demo")
        XCTAssertEqual(model.guideStep, .overview)
        try await model.choose("local")
        XCTAssertNil(model.guideStep)
        try await model.choose("demo")
        XCTAssertEqual(model.guideStep, .overview)
    }
}
