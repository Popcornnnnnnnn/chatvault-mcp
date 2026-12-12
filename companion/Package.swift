// swift-tools-version: 5.9
// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import PackageDescription

let package = Package(
    name: "WeChatCompanion",
    platforms: [.macOS(.v13)],
    products: [.executable(name: "wechat-companion", targets: ["WeChatCompanion"])],
    targets: [.executableTarget(name: "WeChatCompanion")]
)
