// Copyright (C) 2026 chatvault-mcp contributors
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License, version 3 or later.

import Foundation
import AppKit
import ApplicationServices
import CoreGraphics
import Vision

struct WindowInfo {
    let pid: Int
    let id: Int
    let owner: String
    let name: String
    let x: CGFloat
    let y: CGFloat
    let w: CGFloat
    let h: CGFloat
}

struct OCRItem {
    let x: CGFloat
    let y: CGFloat
    let w: CGFloat
    let h: CGFloat
    let text: String
    var center: CGPoint { CGPoint(x: x + w / 2, y: y + h / 2) }
}

func env(_ name: String, _ fallback: String? = nil) -> String? {
    ProcessInfo.processInfo.environment[name] ?? fallback
}

func debug(_ message: String) {
    if env("CHATVAULT_WECHAT_HELPER_DEBUG") != nil {
        FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    }
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

func emit(_ object: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
    exit(0)
}

func run(_ path: String, _ args: [String], input: String? = nil, timeout: TimeInterval = 30) -> (Int32, String) {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: path)
    process.arguments = args
    let out = Pipe()
    process.standardOutput = out
    process.standardError = Pipe()
    let stdout = NSMutableData()
    out.fileHandleForReading.readabilityHandler = { handle in
        let data = handle.availableData
        if !data.isEmpty { stdout.append(data) }
    }
    if let input = input {
        let stdin = Pipe()
        process.standardInput = stdin
        try? process.run()
        stdin.fileHandleForWriting.write(input.data(using: .utf8)!)
        stdin.fileHandleForWriting.closeFile()
    } else {
        try? process.run()
    }
    let deadline = Date().addingTimeInterval(timeout)
    while process.isRunning && Date() < deadline { usleep(20_000) }
    if process.isRunning { process.terminate(); usleep(100_000) }
    process.waitUntilExit()
    out.fileHandleForReading.readabilityHandler = nil
    let tail = out.fileHandleForReading.readDataToEndOfFile()
    if !tail.isEmpty { stdout.append(tail) }
    return (process.terminationStatus, String(data: stdout as Data, encoding: .utf8) ?? "")
}

func wxsendBinary() -> (String, [String]) {
    if let raw = env("CHATVAULT_WECHAT_WXSEND_BIN"), !raw.isEmpty {
        return (raw, [])
    }
    let candidates = ["/opt/homebrew/bin/wxsend", "/usr/local/bin/wxsend"]
    for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
        return (path, [])
    }
    return ("/usr/bin/env", ["wxsend"])
}

func wxsend(_ args: [String], timeout: TimeInterval = 20) -> (Int32, String) {
    let (binary, prefix) = wxsendBinary()
    return run(binary, prefix + args, timeout: timeout)
}

func allWindows(onScreenOnly: Bool = true) -> [WindowInfo] {
    let options: CGWindowListOption = onScreenOnly ? [.optionOnScreenOnly, .excludeDesktopElements] : [.optionAll]
    guard let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else { return [] }
    var result: [WindowInfo] = []
    for item in list {
        let pid = (item[kCGWindowOwnerPID as String] as? Int) ?? 0
        let owner = (item[kCGWindowOwnerName as String] as? String) ?? ""
        let id = (item[kCGWindowNumber as String] as? Int) ?? 0
        let name = (item[kCGWindowName as String] as? String) ?? ""
        let layer = (item[kCGWindowLayer as String] as? Int) ?? 0
        let alpha = (item[kCGWindowAlpha as String] as? Double) ?? 1
        guard layer == 0, alpha > 0.5 else { continue }
        guard let bounds = item[kCGWindowBounds as String] as? [String: Any] else { continue }
        let x = CGFloat((bounds["X"] as? NSNumber)?.doubleValue ?? 0)
        let y = CGFloat((bounds["Y"] as? NSNumber)?.doubleValue ?? 0)
        let w = CGFloat((bounds["Width"] as? NSNumber)?.doubleValue ?? 0)
        let h = CGFloat((bounds["Height"] as? NSNumber)?.doubleValue ?? 0)
        if w <= 1 || h <= 1 { continue }
        result.append(WindowInfo(pid: pid, id: id, owner: owner, name: name, x: x, y: y, w: w, h: h))
    }
    return result
}

func wechatWindows() -> [WindowInfo] {
    allWindows().filter { ($0.owner == "WeChat" || $0.owner == "Weixin") && $0.w > 100 && $0.h > 100 }
}

func mainWindow() -> WindowInfo {
    let windows = wechatWindows()
    guard let best = windows.max(by: { $0.w * $0.h < $1.w * $1.h }) else {
        fail("WeChat window not found")
    }
    return best
}

func callWindow() -> WindowInfo? {
    let main = mainWindow()
    let candidates = wechatWindows().filter { win in
        win.id != main.id && win.w < 500 && win.h > 400 &&
            (win.name.lowercased().contains("call") || win.name.contains("通话") || (win.w > 250 && win.h > 500))
    }
    return candidates.max(by: { $0.w * $0.h < $1.w * $1.h })
}

func activateWeChat(_ pid: Int) {
    _ = run("/usr/bin/osascript", ["-e", "tell application \"WeChat\" to activate"], timeout: 5)
    NSRunningApplication(processIdentifier: pid_t(pid))?.activate(options: [.activateAllWindows])
    usleep(450_000)
}

func moveMouse(_ point: CGPoint) {
    let source = CGEventSource(stateID: .combinedSessionState)
    CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    usleep(40_000)
}

func click(_ point: CGPoint) {
    let source = CGEventSource(stateID: .combinedSessionState)
    moveMouse(point)
    CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    usleep(70_000)
    CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    usleep(120_000)
}

func pressKey(_ code: CGKeyCode, flags: CGEventFlags = []) {
    let source = CGEventSource(stateID: .combinedSessionState)
    let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true)
    down?.flags = flags
    down?.post(tap: .cghidEventTap)
    usleep(70_000)
    let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)
    up?.flags = flags
    up?.post(tap: .cghidEventTap)
    usleep(100_000)
}

func pasteText(_ text: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(text, forType: .string)
    pressKey(9, flags: .maskCommand)
}

func osascript(_ script: String) {
    _ = run("/usr/bin/osascript", ["-e", script], timeout: 10)
}

func selectWindowMenu(_ item: String) {
    let escaped = item.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
    osascript("tell application \"System Events\" to tell process \"WeChat\" to click menu item \"\(escaped)\" of menu 1 of menu bar item \"Window\" of menu bar 1")
}

func selectChatsPage(_ pid: Int) {
    activateWeChat(pid)
    selectWindowMenu("Chats")
    usleep(700_000)
}

func capture(_ rect: CGRect, name: String = "region") -> String? {
    let path = "/tmp/chatvault-wx-\(getpid())-\(name).png"
    try? FileManager.default.removeItem(atPath: path)
    let status = run("/usr/sbin/screencapture", ["-x", "-R",
        "\(Int(rect.origin.x)),\(Int(rect.origin.y)),\(Int(rect.width)),\(Int(rect.height))", path], timeout: 10).0
    if status != 0 || !FileManager.default.fileExists(atPath: path) { return nil }
    return path
}

func ocr(_ rect: CGRect, name: String = "region") -> [OCRItem] {
    guard let path = capture(rect, name: name) else { debug("capture failed \(rect)"); return [] }
    defer { try? FileManager.default.removeItem(atPath: path) }
    guard let image = NSImage(contentsOfFile: path),
          let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return [] }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = false
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    try? handler.perform([request])
    let pixelW = CGFloat(cg.width), pixelH = CGFloat(cg.height)
    let sx = rect.width / max(1, pixelW), sy = rect.height / max(1, pixelH)
    var result: [OCRItem] = []
    for observation in request.results ?? [] {
        guard let candidate = observation.topCandidates(1).first else { continue }
        let box = observation.boundingBox
        let w = CGFloat(box.width) * pixelW * sx
        let h = CGFloat(box.height) * pixelH * sy
        let x = rect.origin.x + CGFloat(box.minX) * pixelW * sx
        let y = rect.origin.y + (1 - CGFloat(box.maxY)) * pixelH * sy
        result.append(OCRItem(x: x, y: y, w: w, h: h, text: candidate.string))
    }
    debug("ocr \(name): \(result.map { $0.text }.joined(separator: " | "))")
    return result
}

func findOCR(_ items: [OCRItem], containing needles: [String], minY: CGFloat? = nil) -> OCRItem? {
    for needle in needles {
        let lower = needle.lowercased()
        if let item = items.first(where: {
            $0.text.lowercased().contains(lower) && (minY == nil || $0.y >= minY!)
        }) { return item }
    }
    return nil
}

func stateDirectory() -> URL {
    let base: URL
    if let raw = env("CHATVAULT_WECHAT_HELPER_STATE_DIR"), !raw.isEmpty {
        base = URL(fileURLWithPath: (raw as NSString).expandingTildeInPath, isDirectory: true)
    } else {
        base = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/share/chatvault-mcp/wechat-ui-helper", isDirectory: true)
    }
    try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
    try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: base.path)
    return base
}

func loadState() -> [String: [String: Any]] {
    let file = stateDirectory().appendingPathComponent("state.json")
    guard let data = try? Data(contentsOf: file),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: [String: Any]] else { return [:] }
    return object
}

func saveState(_ state: [String: [String: Any]]) {
    let file = stateDirectory().appendingPathComponent("state.json")
    if let data = try? JSONSerialization.data(withJSONObject: state, options: [.sortedKeys]) {
        try? data.write(to: file, options: .atomic)
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
    }
}

func aliases() -> [String: String] {
    guard let raw = env("CHATVAULT_WECHAT_HELPER_ALIASES"), let data = raw.data(using: .utf8),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: String] else { return [:] }
    return object
}

func sidebarChats() -> [String] {
    let (status, output) = wxsend(["chats"], timeout: 15)
    debug("wxsend chats status=\(status) out=\(output.prefix(120))")
    guard status == 0, let data = output.data(using: .utf8),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let rows = object["chats"] as? [[String: Any]] else { return [] }
    var seen = Set<String>()
    var names: [String] = []
    for row in rows {
        let title = ((row["name"] as? String) ?? (row["title"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if title.isEmpty || title.hasSuffix("...") || title.hasSuffix("…") { continue }
        if seen.insert(title).inserted { names.append(title) }
    }
    return names
}

func matches(target: String) -> [[String: String]] {
    let alias = aliases()
    if let display = alias[target] {
        return [["target_id": target, "display_name": display]]
    }
    let main = mainWindow()
    selectChatsPage(main.pid)
    let names = sidebarChats()
    let normalized = target.trimmingCharacters(in: .whitespacesAndNewlines)
    let exact = names.filter { $0 == normalized }
    if !exact.isEmpty {
        return exact.map { ["target_id": normalized, "display_name": $0] }
    }
    return []
}

func displayTitle(for targetID: String) -> String {
    aliases()[targetID] ?? targetID
}

func normalizeOCR(_ value: String) -> String {
    value.components(separatedBy: .whitespacesAndNewlines).joined()
}

func waitForWindow(_ predicate: (WindowInfo) -> Bool, timeout: TimeInterval) -> WindowInfo? {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if let found = allWindows().first(where: predicate) { return found }
        usleep(150_000)
    }
    return nil
}

func dial(_ targetID: String, _ attemptKey: String) -> Never {
    let title = displayTitle(for: targetID)
    var state = loadState()
    if let existing = state[attemptKey] {
        guard (existing["target_id"] as? String) == targetID, callWindow() != nil else {
            fail("Attempt key already used or bound to another target")
        }
        let verified = (existing["native_verified"] as? Bool) ?? false
        emit(["target_id": targetID, "attempt_key": attemptKey, "native_verified": verified])
    }
    let main = mainWindow()
    selectChatsPage(main.pid)
    activateWeChat(main.pid)
    // Let wxsend verify the exact chat title before touching call controls.
    let (openStatus, openOutput) = wxsend(["open", title], timeout: 25)
    if openStatus != 0 {
        fail("Cannot open chat: \(openOutput)")
    }
    usleep(500_000)
    let current = mainWindow()
    activateWeChat(current.pid)
    let menuPoint = CGPoint(x: current.x + current.w - 71, y: current.y + 27)
    click(menuPoint)
    usleep(700_000)
    let windowRect = CGRect(x: current.x, y: current.y, width: current.w, height: current.h)
    let menuItems = ocr(windowRect, name: "callmenu")
    guard let voice = menuItems.first(where: {
        let lower = $0.text.lowercased()
        return (lower.contains("voice call") || $0.text.contains("语音通话")) &&
            $0.x > current.x + current.w * 0.6 && $0.y < current.y + 200
    }) else {
        fail("Voice call menu item not found")
    }
    click(voice.center)
    guard let call = waitForWindow({ $0.owner == "WeChat" && $0.id != current.id && $0.w < 500 && $0.w > 200 && $0.h > 400 }, timeout: 8) else {
        fail("Call window did not open")
    }
    usleep(700_000)
    let callRect = CGRect(x: call.x, y: call.y, width: call.w, height: call.h)
    let callItems = ocr(callRect, name: "callwindow")
    let expected = normalizeOCR(title)
    let verified = callItems.contains { normalizeOCR($0.text).contains(expected) }
    state[attemptKey] = [
        "target_id": targetID,
        "title": title,
        "started_at": Date().timeIntervalSince1970,
        "last_elapsed": 0,
        "native_verified": verified,
        "ended": false,
    ]
    saveState(state)
    emit(["target_id": targetID, "attempt_key": attemptKey, "native_verified": verified])
}

func waitCall(_ targetID: String, _ attemptKey: String, timeout: Int?) -> Never {
    var state = loadState()
    guard var entry = state[attemptKey], (entry["target_id"] as? String) == targetID else {
        fail("Unknown call attempt")
    }
    let started = (entry["started_at"] as? Double) ?? Date().timeIntervalSince1970
    let previous = (entry["last_elapsed"] as? Int) ?? 0
    var elapsed = previous
    let deadline = timeout.map { Date().addingTimeInterval(Double($0)) }
    let untimedDeadline = Date().addingTimeInterval(3600)
    while true {
        let found = callWindow() != nil
        if !found {
            let nowElapsed = max(previous, Int(Date().timeIntervalSince1970 - started))
            entry["last_elapsed"] = nowElapsed
            entry["ended"] = true
            state[attemptKey] = entry
            saveState(state)
            emit(["target_id": targetID, "attempt_key": attemptKey, "ended": true,
                  "elapsed": nowElapsed, "native_verified": true])
        }
        if let timeout = timeout {
            elapsed = max(previous, min(timeout, Int(Date().timeIntervalSince1970 - started)))
            if Date() >= (deadline ?? Date()) || elapsed >= timeout {
                entry["last_elapsed"] = elapsed
                entry["ended"] = false
                state[attemptKey] = entry
                saveState(state)
                emit(["target_id": targetID, "attempt_key": attemptKey, "ended": false,
                      "elapsed": elapsed, "native_verified": true])
            }
        } else if Date() > untimedDeadline {
            fail("Call wait timed out")
        }
        usleep(250_000)
    }
}

func hangup(_ targetID: String, _ attemptKey: String) -> Never {
    var state = loadState()
    guard var entry = state[attemptKey], (entry["target_id"] as? String) == targetID else {
        fail("Unknown call attempt")
    }
    guard let call = callWindow() else {
        emit(["target_id": targetID, "attempt_key": attemptKey, "ok": true, "native_verified": true])
    }
    let rect = CGRect(x: call.x, y: call.y, width: call.w, height: call.h)
    let items = ocr(rect, name: "hangup")
    guard let button = findOCR(items, containing: ["Cancel", "Hang Up", "End Call", "End", "取消", "挂断", "结束"],
                               minY: call.y + call.h * 0.55) else {
        fail("Hangup button not found")
    }
    click(CGPoint(x: button.center.x, y: button.center.y - 42))
    let deadline = Date().addingTimeInterval(6)
    while Date() < deadline {
        if callWindow() == nil {
            entry["ended"] = true
            state[attemptKey] = entry
            saveState(state)
            emit(["target_id": targetID, "attempt_key": attemptKey, "ok": true, "native_verified": true])
        }
        usleep(200_000)
    }
    fail("Hangup not confirmed")
}

func findPickerWindow() -> WindowInfo? {
    wechatWindows().filter { $0.name.lowercased().contains("select file") && $0.w > 700 && $0.h > 500 }
        .max(by: { $0.w * $0.h < $1.w * $1.h })
}

func closeStandaloneMoments() {
    let deadline = Date().addingTimeInterval(6)
    while Date() < deadline {
        let extras = wechatWindows().filter { $0.name == "Moments" && $0.w > 450 && $0.h > 600 }
        guard let extra = extras.first else { return }
        activateWeChat(extra.pid)
        click(CGPoint(x: extra.x + extra.w / 2, y: extra.y + 15))
        usleep(250_000)
        pressKey(13, flags: .maskCommand)
        usleep(600_000)
    }
}

func ensureDiscoverPage(_ pid: Int) {
    activateWeChat(pid)
    let main = mainWindow()
    click(CGPoint(x: main.x + 29, y: main.y + 256))
    usleep(800_000)
}

func findComposeWindow() -> WindowInfo? {
    wechatWindows().first { $0.name == "Moments" && $0.w >= 300 && $0.w <= 450 && $0.h >= 400 && $0.h <= 600 }
}

func publishMoment(_ payload: [String: Any]) -> Never {
    let text = (payload["text"] as? String) ?? ""
    let audience = (payload["audience"] as? String) ?? "public"
    if text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        fail("Publish requires text")
    }
    if audience != "self" && audience != "public" {
        fail("Unsupported audience: \(audience)")
    }
    guard let image = env("CHATVAULT_WECHAT_HELPER_IMAGE"), FileManager.default.isReadableFile(atPath: image) else {
        fail("Set CHATVAULT_WECHAT_HELPER_IMAGE to a readable image for the WeChat picker")
    }
    let (current, _) = openMomentsFeed()
    debug("publish main=\(current.x),\(current.y),\(current.w),\(current.h) windows=\(wechatWindows().map { "\($0.name):\($0.w)x\($0.h)" })")
    activateWeChat(current.pid)
    click(CGPoint(x: current.x + 1086, y: current.y + 27))
    var picker = waitForPickerWindow(timeout: 3)
    if picker == nil {
        click(CGPoint(x: current.x + 1086, y: current.y + 27))
        picker = waitForPickerWindow(timeout: 6)
    }
    guard let picker = picker else { fail("File picker did not open") }
    usleep(500_000)
    pressKey(5, flags: [.maskCommand, .maskShift])
    usleep(800_000)
    pasteText(image)
    usleep(500_000)
    pressKey(36)
    usleep(1_000_000)
    let pickerRect = CGRect(x: picker.x, y: picker.y, width: picker.w, height: picker.h)
    let pickerItems = ocr(pickerRect, name: "picker")
    guard let open = findOCR(pickerItems, containing: ["Open", "打开"], minY: picker.y + picker.h * 0.7) else {
        fail("Picker Open button not found")
    }
    click(open.center)
    usleep(1_200_000)
    guard let compose = findComposeWindow() else { fail("Moments compose window did not open") }
    activateWeChat(compose.pid)
    let composeRect = CGRect(x: compose.x, y: compose.y, width: compose.w, height: compose.h)
    click(CGPoint(x: compose.x + compose.w / 2, y: compose.y + 46))
    pasteText(text)
    usleep(600_000)
    var composeItems = ocr(composeRect, name: "compose")
    let wantPrivate = audience == "self"
    let currentAudience = findOCR(composeItems, containing: [wantPrivate ? "Private" : "All", "Visible To", "公开", "私密"])
    let audiencePoint = currentAudience?.center ?? CGPoint(x: compose.x + compose.w - 68, y: compose.y + compose.h - 122)
    click(audiencePoint)
    usleep(700_000)
    var popup = findPickerLikeWindow(widthMin: 300, widthMax: 450, heightMin: 350, heightMax: 550, name: nil)
    if popup == nil {
        popup = composeWindowExpanded()
    }
    guard let popupWindow = popup else { fail("Audience popup did not open") }
    let popupRect = CGRect(x: popupWindow.x, y: popupWindow.y, width: popupWindow.w, height: popupWindow.h)
    let popupItems = ocr(popupRect, name: "audience")
    let choice = findOCR(popupItems, containing: [wantPrivate ? "Private" : "All", wantPrivate ? "Just me" : "All contacts"])
    guard let choiceItem = choice else { fail("Audience option not found") }
    click(choiceItem.center)
    usleep(400_000)
    let afterChoice = ocr(popupRect, name: "audience2")
    guard let ok = findOCR(afterChoice, containing: ["OK", "确定"]) else { fail("Audience OK not found") }
    click(ok.center)
    usleep(700_000)
    composeItems = ocr(composeRect, name: "compose2")
    guard let post = findOCR(composeItems, containing: ["Post", "发表"], minY: compose.y + compose.h * 0.65) else {
        fail("Post button not found")
    }
    click(post.center)
    let deadline = Date().addingTimeInterval(8)
    while Date() < deadline {
        if findComposeWindow() == nil && findPickerWindow() == nil {
            emit(["ok": true, "operation_id": payload["operation_id"] ?? "",
                  "native_verified": false])
        }
        usleep(200_000)
    }
    fail("Compose window did not close after Post")
}

func waitForPickerWindow(timeout: TimeInterval) -> WindowInfo? {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if let found = findPickerWindow() { return found }
        usleep(150_000)
    }
    return nil
}

func findPickerLikeWindow(widthMin: CGFloat, widthMax: CGFloat, heightMin: CGFloat, heightMax: CGFloat, name: String?) -> WindowInfo? {
    wechatWindows().first { win in
        win.w >= widthMin && win.w <= widthMax && win.h >= heightMin && win.h <= heightMax &&
            (name == nil || win.name.contains(name!)) && win.name != "Weixin" && win.name != "Moments"
    }
}

func composeWindowExpanded() -> WindowInfo? {
    wechatWindows().filter { $0.w >= 300 && $0.w <= 450 && $0.h >= 350 && $0.h <= 550 }
        .max(by: { $0.w * $0.h < $1.w * $1.h })
}


func mappedAlias(_ id: String) -> String? {
    guard let raw = aliases()[id] else { return nil }
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

func requireMappedAlias(_ id: String, _ label: String) -> String {
    guard let value = mappedAlias(id) else {
        fail("Missing \(label) mapping for \(id) in CHATVAULT_WECHAT_HELPER_ALIASES")
    }
    return value
}

func openMomentsFeed() -> (WindowInfo, [OCRItem]) {
    closeStandaloneMoments()
    let main = mainWindow()
    ensureDiscoverPage(main.pid)
    let discover = mainWindow()
    activateWeChat(discover.pid)
    let navRect = CGRect(x: discover.x, y: discover.y, width: discover.w, height: discover.h)
    var navItems: [OCRItem] = []
    for attempt in 0..<2 {
        click(CGPoint(x: discover.x + 136, y: discover.y + 79))
        let deadline = Date().addingTimeInterval(1.5)
        while Date() < deadline {
            usleep(250_000)
            navItems = ocr(navRect, name: "navcheck")
            if navItems.count > 8 { break }
        }
        if navItems.count > 8 { break }
        debug("moments navigation retry \(attempt)")
    }
    if navItems.count <= 8 { fail("Moments feed did not load") }
    let current = mainWindow()
    activateWeChat(current.pid)
    return (current, navItems)
}

func readMoments(_ window: WindowInfo, name: String = "moments") -> [OCRItem] {
    ocr(CGRect(x: window.x, y: window.y + 30, width: window.w, height: window.h - 30), name: name)
}

func scrollMoments(_ window: WindowInfo, down: Bool, events: Int = 3, delta: Int32 = 900) {
    let point = CGPoint(x: window.x + window.w * 0.5, y: window.y + window.h * 0.55)
    moveMouse(point)
    let source = CGEventSource(stateID: .combinedSessionState)
    for _ in 0..<events {
        CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 1,
                wheel1: down ? -delta : delta, wheel2: 0, wheel3: 0)?
            .post(tap: .cghidEventTap)
        usleep(20_000)
    }
    usleep(350_000)
}

func findMomentPost(_ postID: String) -> (WindowInfo, [OCRItem], OCRItem) {
    let needle = normalizeOCR(requireMappedAlias(postID, "Moments post"))
    if needle.isEmpty { fail("Empty Moments post mapping") }
    var (window, items) = openMomentsFeed()
    func match(_ source: [OCRItem]) -> OCRItem? {
        let matches = source.filter { normalizeOCR($0.text).contains(needle) }
        if matches.count > 1 { fail("Ambiguous Moments post target for \(postID)") }
        return matches.first
    }
    func settle(_ windowIn: WindowInfo, _ itemsIn: [OCRItem], _ targetIn: OCRItem) -> (WindowInfo, [OCRItem], OCRItem) {
        var win = windowIn
        var list = itemsIn
        var hit = targetIn
        for _ in 0..<3 {
            if findTimestampAnchor(list, target: hit) != nil { break }
            if hit.y <= win.y + win.h * 0.55 { break }
            scrollMoments(win, down: true, events: 1, delta: 180)
            win = mainWindow()
            list = readMoments(win)
            guard let next = match(list) else { break }
            hit = next
        }
        return (win, list, hit)
    }
    if let found = match(items) { return settle(window, items, found) }
    // Feed scroll position survives navigation. Go to the top first, then scan down.
    scrollMoments(window, down: false, events: 60, delta: 1400)
    usleep(400_000)
    window = mainWindow()
    items = readMoments(window)
    if let found = match(items) { return settle(window, items, found) }
    for _ in 0..<24 {
        scrollMoments(window, down: true, events: 1, delta: 850)
        window = mainWindow()
        items = readMoments(window)
        if let found = match(items) { return settle(window, items, found) }
    }
    fail("Moments post target not visible for \(postID)")
}

func labelMatches(_ text: String, _ needle: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if needle.range(of: "[A-Za-z]", options: .regularExpression) != nil {
        let words = trimmed.lowercased().components(separatedBy: CharacterSet.alphanumerics.inverted).filter { !$0.isEmpty }
        let wanted = needle.lowercased().components(separatedBy: CharacterSet.alphanumerics.inverted).filter { !$0.isEmpty }
        if wanted.isEmpty || words.count < wanted.count { return false }
        for index in 0...(words.count - wanted.count) {
            if Array(words[index..<(index + wanted.count)]) == wanted { return true }
        }
        return false
    }
    return normalizeOCR(trimmed).contains(normalizeOCR(needle))
}

func findActionItem(_ items: [OCRItem], target: OCRItem, needles: [String]) -> OCRItem? {
    let candidates = items.filter { item in
        guard item.y > target.y + target.h - 4, item.y < target.y + 760 else { return false }
        return needles.contains { labelMatches(item.text, $0) }
    }.sorted { abs($0.y - target.y) < abs($1.y - target.y) }
    return candidates.first
}

func findLabelItem(_ items: [OCRItem], needles: [String], minY: CGFloat? = nil, maxY: CGFloat? = nil) -> OCRItem? {
    items.filter { item in
        (minY == nil || item.y >= minY!) && (maxY == nil || item.y <= maxY!) &&
            needles.contains { labelMatches(item.text, $0) }
    }.sorted { $0.y < $1.y }.first
}

func isDotControl(_ text: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    let dots = CharacterSet(charactersIn: ".·•●○◦∙⋅…")
    return trimmed.count >= 2 && trimmed.count <= 5 && trimmed.unicodeScalars.allSatisfy { dots.contains($0) }
}

func findTimestampAnchor(_ items: [OCRItem], target: OCRItem) -> OCRItem? {
    let patterns = [
        "ago", "yesterday", "today", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "分钟前", "小时前", "天前", "周前", "月前", "年前", "昨天", "今天",
    ]
    let datePattern = #"(\d{1,2}:\d{2}|\d{4}/\d{1,2}/\d{1,2}|\d+\s*(second|minute|hour|day|week|month|year))"#
    let candidates = items.filter { item in
        guard item.y > target.y + target.h - 4, item.y < target.y + 850 else { return false }
        let lower = item.text.lowercased()
        if patterns.contains(where: { lower.contains($0) }) { return true }
        return item.text.range(of: datePattern, options: .regularExpression) != nil
    }.sorted { $0.y < $1.y }
    return candidates.first
}

func rightClick(_ point: CGPoint) {
    let source = CGEventSource(stateID: .combinedSessionState)
    moveMouse(point)
    CGEvent(mouseEventSource: source, mouseType: .rightMouseDown, mouseCursorPosition: point, mouseButton: .right)?
        .post(tap: .cghidEventTap)
    usleep(70_000)
    CGEvent(mouseEventSource: source, mouseType: .rightMouseUp, mouseCursorPosition: point, mouseButton: .right)?
        .post(tap: .cghidEventTap)
    usleep(150_000)
}

func openMomentActionArea(window: WindowInfo, target: OCRItem, items: [OCRItem]) -> [OCRItem] {
    let menuLabels = ["Like", "Cancel", "Unlike", "Comment", "赞", "取消", "取消赞", "评论"]
    // The action control is a pair of dots at the post timestamp row. OCR
    // sometimes sees it and sometimes drops the tiny glyphs, so use the
    // timestamp row as a geometric fallback.
    let anchors = items.filter { item in
        item.y > target.y + target.h - 4 && item.y < target.y + 850 && isDotControl(item.text)
    }.sorted { $0.y < $1.y }
    var points: [CGPoint] = []
    if let stamp = findTimestampAnchor(items, target: target) {
        let base = CGPoint(x: stamp.x + 445, y: stamp.center.y)
        points.append(base)
        points.append(CGPoint(x: base.x - 5, y: base.y))
        points.append(CGPoint(x: base.x + 5, y: base.y))
        points.append(CGPoint(x: base.x, y: base.y - 4))
        points.append(CGPoint(x: base.x, y: base.y + 4))
    }
    points.append(contentsOf: anchors.map { $0.center })
    if points.isEmpty { fail("Moments post action control not found") }
    for point in points {
        click(point)
        usleep(650_000)
        let menuItems = readMoments(window, name: "momentmenu")
        if findLabelItem(menuItems, needles: menuLabels, minY: target.y + target.h - 4) != nil {
            return menuItems
        }
    }
    fail("Moments post action menu did not open")
}

func validateMappedName(_ id: Any?, items: [OCRItem], nearY: CGFloat, label: String) {
    guard let id = id as? String, let name = mappedAlias(id) else { return }
    let needle = normalizeOCR(name)
    guard !needle.isEmpty else { return }
    guard items.contains(where: { abs($0.y - nearY) < 460 && normalizeOCR($0.text).contains(needle) }) else {
        fail("Mapped \(label) name is not visible near the target")
    }
}

func momentPostID(_ payload: [String: Any]) -> String {
    guard let postID = (payload["post_id"] as? String) ?? (payload["target"] as? String), !postID.isEmpty else {
        fail("Missing Moments post identity")
    }
    return postID
}

func findInputItem(_ items: [OCRItem], window: WindowInfo, contains needles: [String]) -> OCRItem? {
    // The comment input sits at the bottom of the post; earlier lines may also
    // contain the word Reply as part of an existing comment.
    items.filter { item in
        item.y > window.y + window.h * 0.35 &&
            needles.contains { labelMatches(item.text, $0) || normalizeOCR(item.text).contains(normalizeOCR($0)) }
    }.sorted { $0.y > $1.y }.first
}

func submitMomentText(_ text: String, window: WindowInfo, inputNeedles: [String]) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { fail("Moments comment requires text") }
    var items = readMoments(window, name: "commentinput")
    if let input = findInputItem(items, window: window, contains: inputNeedles) {
        click(CGPoint(x: max(input.x + 80, window.x + 620), y: input.center.y))
        usleep(350_000)
    }
    pasteText(text)
    usleep(600_000)
    items = readMoments(window, name: "commentfilled")
    guard let send = findLabelItem(items, needles: ["Send", "发送"], minY: window.y + window.h * 0.4) else {
        fail("Moments comment Send control not found")
    }
    click(send.center)
    usleep(1_000_000)
    let after = readMoments(window, name: "commentafter")
    let needle = normalizeOCR(String(trimmed.prefix(24)))
    return !needle.isEmpty && after.contains { normalizeOCR($0.text).contains(needle) }
}

func likeMoment(_ payload: [String: Any], actionEnabled: Bool) -> Never {
    let postID = momentPostID(payload)
    guard let wanted = payload["enabled"] as? Bool, wanted == actionEnabled else {
        fail("Moments like action and enabled state disagree")
    }
    let (window, items, target) = findMomentPost(postID)
    validateMappedName(payload["author"], items: items, nearY: target.y, label: "author")
    let menuItems = openMomentActionArea(window: window, target: target, items: items)
    let desired = wanted ? ["Like", "赞"] : ["Cancel", "取消", "取消赞", "Unlike"]
    let opposite = wanted ? ["Cancel", "取消", "取消赞", "Unlike"] : ["Like", "赞"]
    if let chosen = findActionItem(menuItems, target: target, needles: desired) {
        click(chosen.center)
    } else if findActionItem(menuItems, target: target, needles: opposite) != nil {
        pressKey(53)
    } else {
        fail("Moments like state control not found")
    }
    usleep(800_000)
    emit(["ok": true, "operation_id": payload["operation_id"] ?? "", "native_verified": false])
}

func openPostDetails(_ window: WindowInfo, target: OCRItem) {
    click(target.center)
    usleep(850_000)
}

func commentMoment(_ payload: [String: Any], reply: Bool) -> Never {
    let postID = momentPostID(payload)
    guard let text = payload["text"] as? String, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        fail("Moments comment requires text")
    }
    let (window, items, target) = findMomentPost(postID)
    validateMappedName(payload["author"], items: items, nearY: target.y, label: "author")
    if reply {
        guard let parent = payload["parent"] as? String, !parent.isEmpty else { fail("Missing reply parent") }
        let parentNeedle = normalizeOCR(requireMappedAlias(parent, "Moments parent comment"))
        func parentMatches(_ source: [OCRItem]) -> [OCRItem] {
            source.filter { !parentNeedle.isEmpty && normalizeOCR($0.text).contains(parentNeedle) }
        }
        var sourceItems = items
        var matches = parentMatches(sourceItems)
        if matches.isEmpty {
            for _ in 0..<5 {
                scrollMoments(window, down: true, events: 1, delta: 420)
                sourceItems = readMoments(window, name: "momentcomments")
                matches = parentMatches(sourceItems)
                if !matches.isEmpty { break }
            }
        }
        if matches.count > 1 { fail("Ambiguous parent comment target for \(parent)") }
        guard let parentItem = matches.first else { fail("Parent comment target not visible for \(parent)") }
        validateMappedName(payload["destination"], items: sourceItems, nearY: parentItem.y, label: "destination")
        rightClick(parentItem.center)
        usleep(650_000)
        let contextItems = readMoments(window, name: "commentmenu")
        guard let replyItem = contextItems.filter({ item in
            item.x >= parentItem.x + 40 && item.y >= parentItem.y &&
                item.y <= parentItem.y + 320 &&
                (["Reply", "回复"].contains { labelMatches(item.text, $0) })
        }).sorted(by: { $0.y < $1.y }).first else {
            fail("Moments reply control not found")
        }
        click(replyItem.center)
        usleep(800_000)
        let verified = submitMomentText(text, window: window, inputNeedles: ["Reply", "回复"])
        emit(["ok": true, "operation_id": payload["operation_id"] ?? "", "native_verified": verified])
    }
    let menuItems = openMomentActionArea(window: window, target: target, items: items)
    guard let comment = findActionItem(menuItems, target: target, needles: ["Comment", "评论"]) else {
        fail("Moments comment control not found")
    }
    click(comment.center)
    usleep(800_000)
    let verified = submitMomentText(text, window: window, inputNeedles: ["Comment", "评论"])
    emit(["ok": true, "operation_id": payload["operation_id"] ?? "", "native_verified": verified])
}

func handleCall(_ payload: [String: Any]) -> Never {
    guard let op = payload["op"] as? String else { fail("Missing op") }
    switch op {
    case "matches":
        guard let target = payload["target"] as? String else { fail("Missing target") }
        emit(["matches": matches(target: target)])
    case "dial":
        guard let target = payload["target_id"] as? String,
              let key = payload["attempt_key"] as? String else { fail("Missing dial identity") }
        dial(target, key)
    case "wait":
        guard let target = payload["target_id"] as? String,
              let key = payload["attempt_key"] as? String else { fail("Missing wait identity") }
        let timeout = payload["timeout"] as? Int
        waitCall(target, key, timeout: timeout)
    case "hangup":
        guard let target = payload["target_id"] as? String,
              let key = payload["attempt_key"] as? String else { fail("Missing hangup identity") }
        hangup(target, key)
    default:
        fail("Unknown call op")
    }
}

func handleMoments(_ payload: [String: Any]) -> Never {
    guard let action = payload["action"] as? String else { fail("Missing action") }
    switch action {
    case "publish":
        publishMoment(payload)
    case "like":
        likeMoment(payload, actionEnabled: true)
    case "unlike":
        likeMoment(payload, actionEnabled: false)
    case "comment":
        commentMoment(payload, reply: false)
    case "reply":
        commentMoment(payload, reply: true)
    default:
        fail("Unknown moments action")
    }
}

let input = String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8) ?? ""
guard let payload = try? JSONSerialization.jsonObject(with: input.data(using: .utf8)!) as? [String: Any] else {
    fail("Invalid JSON input")
}
debug("postEventAccess=\(CGPreflightPostEventAccess()) screenCapture=\(CGPreflightScreenCaptureAccess())")
if payload["op"] != nil {
    handleCall(payload)
} else {
    handleMoments(payload)
}
