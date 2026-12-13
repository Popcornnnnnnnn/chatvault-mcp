// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import XCTest

@testable import WeChatDesk

final class PresentationTests: XCTestCase {
    func testLosslessPayloadAndNull() throws {
        let item: Value = ["ok": true, "n": 1, "a": .null, "b": false, "name": "你好", "items": [true, 1, "1", .null]]
        XCTAssertEqual(try JSONDecoder().decode(Value.self, from: Data(item.pretty.utf8)), item)
        XCTAssertNotEqual(item["items"][1], item["ok"])
        XCTAssertNotEqual(item["items"][1], item["items"][2])
        XCTAssertThrowsError(try JSONDecoder().decode(Value.self, from: Data("1.25".utf8)))
    }
    func testRenderAndAmounts() {
        XCTAssertEqual(
            render("{{ok}} {title} {account}", with: ["title": "A", "account": "{title}"]), "{ok} A {title}")
        XCTAssertEqual(amount(101, "HKD"), "HKD 1.01")
        XCTAssertEqual(amount(1_000_000_000_000, "CNY"), "CNY 10000000000.00")
    }
    func testSiteImport() throws {
        let rows = try importedSites("a.invalid side\nb.invalid window\nc.invalid browser")
        XCTAssertEqual(rows.count, 3)
        XCTAssertTrue(rows.allSatisfy { $0["enabled"].bool })
        XCTAssertThrowsError(try importedSites("wrong.invalid file"))
        XCTAssertThrowsError(try importedSites("a.invalid browser x"))
    }
}
