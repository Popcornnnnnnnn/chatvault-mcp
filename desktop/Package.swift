// swift-tools-version: 5.9
// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import PackageDescription

let package = Package(
    name: "WeChatDesk",
    platforms: [.macOS(.v13)],
    products: [.executable(name: "wechat-desk", targets: ["WeChatDesk"])],
    targets: [
        .executableTarget(name: "WeChatDesk"),
        .testTarget(name: "WeChatDeskTests", dependencies: ["WeChatDesk"]),
    ]
)
