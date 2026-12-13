// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Foundation
import XCTest

@testable import WeChatDesk

final class WindowSurveyTests: XCTestCase {
    private func window(_ id: Int32, _ standard: Int = 1, dialogs: Int = 0, epoch: Double = 100) -> WindowSample {
        WindowSample(
            pid: id, launched: Date(timeIntervalSince1970: epoch), counts: .init(standard: standard, dialogs: dialogs))
    }
    private func inspect(_ first: [WindowSample], _ second: [WindowSample]? = nil, access: Bool = true) -> Value {
        WindowSurvey.compare(first, second ?? first, access: access, version: "1.2.3", build: "1000")
    }

    func testAccessibilityTimeBudgetIsSharedAndFinite() {
        XCTAssertEqual(WindowSurvey.remaining(20, now: 10), 0.5)
        XCTAssertEqual(WindowSurvey.remaining(20, now: 19.75), 0.25)
        XCTAssertNil(WindowSurvey.remaining(20, now: 19.999))
        XCTAssertNil(WindowSurvey.remaining(20, now: 21))
    }

    func testMainWindowAndDialogRemainOneApplication() {
        let result = inspect([window(7, dialogs: 1)])
        XCTAssertEqual(result["state"], "observed")
        XCTAssertEqual(result["instances"], 1)
        XCTAssertEqual(result["windows"]["standard"], 1)
        XCTAssertEqual(result["windows"]["dialogs"], 1)
        XCTAssertEqual(result["windows"]["instances_with_standard_windows"], 1)
        XCTAssertEqual(result["windows"]["other"], 0)
    }

    func testDifferentiateChatWindowsFromSeparateApplications() {
        let one = inspect([window(71, 2)])
        let two = inspect([window(71), window(81)])
        XCTAssertEqual(one["windows"]["standard"], two["windows"]["standard"])
        XCTAssertEqual(one["windows"]["instances_with_standard_windows"], 1)
        XCTAssertEqual(two["windows"]["instances_with_standard_windows"], 2)
        XCTAssertEqual(inspect([])["instances"], 0)
        XCTAssertEqual(
            Set(two.fields.keys), ["schema", "state", "instances", "build", "version", "window_access", "windows"])
        XCTAssertEqual(
            Set(two["windows"].fields.keys), ["standard", "dialogs", "other", "instances_with_standard_windows"])
    }

    func testTransientLaunchReuseAndWindowChangeAreUncertain() {
        let a = window(11)
        let b = window(22)
        for (first, last) in [
            ([a, b], [a]), ([a], [a, b]), ([a], [window(11, epoch: 101)]),
            ([a], [window(11, dialogs: 1)]), ([a, a], [a, a]),
        ] {
            let result = inspect(first, last)
            XCTAssertEqual(result["state"], "unavailable")
            XCTAssertEqual(result["code"], "process_or_windows_changed")
            XCTAssertEqual(result["instances"], .null)
            XCTAssertEqual(result["windows"], .null)
        }
    }

    func testMissingAccessOrOneUnreadableWindowSetIsNotZero() {
        let sample = WindowSample(pid: 5, launched: Date(timeIntervalSince1970: 5), counts: nil)
        let a = inspect([sample], access: false)
        let b = inspect([sample, window(8)])
        XCTAssertEqual(a["window_access"], "permission_required")
        XCTAssertEqual(b["window_access"], "unavailable")
        XCTAssertEqual(a["windows"], .null)
        XCTAssertEqual(b["windows"], .null)
    }
}
