// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import AppKit
import ApplicationServices
import Foundation
import Security

/// The process identity is used for comparison only. Nothing from a window's
/// title, descendants, contents or identifier belongs in this report.
struct WindowSample: Equatable {
    struct Counts: Equatable {
        var standard = 0
        var dialogs = 0
        var other = 0
    }

    let pid: pid_t
    let launched: Date
    let counts: Counts?
}

enum WindowSurvey {
    private static let location = URL(fileURLWithPath: "/Applications/WeChat.app", isDirectory: true)
    private static let bundle = "com.tencent.xinWeChat"
    private static let signer =
        #"anchor apple generic and identifier "com.tencent.xinWeChat" and certificate leaf[subject.OU] = "5A4RE8SF68""#
    private static let schema: Value = "wechat.window-survey.v1"

    static func unavailable(_ reason: String) -> Value {
        ["schema": schema, "state": "unavailable", "code": .text(reason)]
    }

    static func compare(
        _ first: [WindowSample], _ second: [WindowSample], access: Bool,
        version: String, build: String
    ) -> Value {
        guard first == second, Set(second.map(\.pid)).count == second.count else {
            return unavailable("process_or_windows_changed")
        }
        var result: Value = [
            "schema": schema, "state": "observed", "version": .text(version),
            "build": .text(build), "instances": .number(second.count),
        ]
        let counts = second.compactMap(\.counts)
        guard access && counts.count == second.count else {
            result["window_access"] = access ? "unavailable" : "permission_required"
            return result
        }
        result["window_access"] = "observed"
        result["windows"] = [
            "standard": .number(counts.reduce(0) { $0 + $1.standard }),
            "dialogs": .number(counts.reduce(0) { $0 + $1.dialogs }),
            "other": .number(counts.reduce(0) { $0 + $1.other }),
            "instances_with_standard_windows": .number(counts.filter { $0.standard > 0 }.count),
        ]
        return result
    }

    // Share a time budget across all instances in one sample. A slow or
    // incomplete Accessibility response prevents reporting partial totals.
    static func remaining(_ deadline: TimeInterval, now: TimeInterval = ProcessInfo.processInfo.systemUptime) -> Float?
    {
        let seconds = deadline - now
        return seconds >= 0.01 ? Float(min(seconds, 0.5)) : nil
    }

    private static func counts(_ pid: pid_t, deadline: TimeInterval) -> WindowSample.Counts? {
        let process = AXUIElementCreateApplication(pid)
        guard let timeout = remaining(deadline),
            AXUIElementSetMessagingTimeout(process, timeout) == .success
        else { return nil }
        var n: CFIndex = 0
        guard AXUIElementGetAttributeValueCount(process, kAXWindowsAttribute as CFString, &n) == .success,
            (0...64).contains(n)
        else { return nil }
        var raw: CFTypeRef?
        guard let windowTimeout = remaining(deadline),
            AXUIElementSetMessagingTimeout(process, windowTimeout) == .success,
            AXUIElementCopyAttributeValue(process, kAXWindowsAttribute as CFString, &raw) == .success,
            let windows = raw as? [AXUIElement], windows.count == n
        else { return nil }
        var tally = WindowSample.Counts()
        for win in windows {
            var sub: CFTypeRef?
            guard let itemTimeout = remaining(deadline),
                AXUIElementSetMessagingTimeout(win, itemTimeout) == .success,
                AXUIElementCopyAttributeValue(win, kAXSubroleAttribute as CFString, &sub) == .success,
                let value = sub as? String
            else { return nil }
            switch value {
            case kAXStandardWindowSubrole: tally.standard += 1
            case kAXDialogSubrole, kAXSystemDialogSubrole: tally.dialogs += 1
            default: tally.other += 1
            }
        }
        return remaining(deadline) == nil ? nil : tally
    }

    private static func sample(
        _ disk: SecStaticCode, _ requirement: SecRequirement,
        access: Bool
    ) throws -> [WindowSample] {
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundle)
        guard apps.count <= 8 else { throw DeskFailure(code: "too_many_instances") }
        let deadline = ProcessInfo.processInfo.systemUptime + 1.5
        return try apps.map { app in
            guard app.bundleURL?.standardizedFileURL == location,
                app.isFinishedLaunching, !app.isTerminated, app.processIdentifier > 0,
                let launch = app.launchDate
            else { throw DeskFailure(code: "unverified_instance") }
            let pid = app.processIdentifier
            var guest: SecCode?
            var file: SecStaticCode?
            let filter = [kSecGuestAttributePid as String: NSNumber(value: pid)] as CFDictionary
            guard SecCodeCopyGuestWithAttributes(nil, filter, [], &guest) == errSecSuccess, let guest,
                SecCodeCheckValidity(guest, .noNetworkAccess, requirement) == errSecSuccess,
                SecCodeCopyStaticCode(guest, [], &file) == errSecSuccess, let file,
                CFEqual(disk, file), !app.isTerminated
            else { throw DeskFailure(code: "unverified_instance") }
            let result = access ? counts(pid, deadline: deadline) : nil
            guard !app.isTerminated else { throw DeskFailure(code: "process_or_windows_changed") }
            return WindowSample(pid: pid, launched: launch, counts: result)
        }.sorted { $0.pid < $1.pid }
    }

    /// Explicit, nonactivating owner check, executed before NSApplication is initialized.
    /// Two observations catch transient launches. Even matching windows prove no login.
    static func observe() -> Value {
        var rule: SecRequirement?
        var code: SecStaticCode?
        let flags = SecCSFlags(
            rawValue: SecCSFlags.noNetworkAccess.rawValue | kSecCSCheckAllArchitectures | kSecCSStrictValidate)
        guard location.resolvingSymlinksInPath() == location,
            SecRequirementCreateWithString(signer as CFString, [], &rule) == errSecSuccess, let rule,
            SecStaticCodeCreateWithPath(location as CFURL, [], &code) == errSecSuccess, let code,
            SecStaticCodeCheckValidity(code, flags, rule) == errSecSuccess,
            let info = Bundle(url: location)?.infoDictionary,
            let version = info["CFBundleShortVersionString"] as? String, let build = info["CFBundleVersion"] as? String,
            version.range(of: #"^[0-9]{1,6}(\.[0-9]{1,6}){1,3}$"#, options: .regularExpression) != nil,
            build.range(of: #"^[0-9]{1,10}$"#, options: .regularExpression) != nil
        else {
            return unavailable("unverified_installation")
        }
        let access = AXIsProcessTrusted()
        do {
            let first = try sample(code, rule, access: access)
            let until = ProcessInfo.processInfo.systemUptime + 1.25
            while ProcessInfo.processInfo.systemUptime < until {
                RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.05))
            }
            guard access == AXIsProcessTrusted() else { return unavailable("access_changed") }
            let last = try sample(code, rule, access: access)
            guard access == AXIsProcessTrusted() else { return unavailable("access_changed") }
            return compare(first, last, access: access, version: version, build: build)
        } catch let failure as DeskFailure { return unavailable(failure.code) } catch {
            return unavailable("probe_unavailable")
        }
    }
}
