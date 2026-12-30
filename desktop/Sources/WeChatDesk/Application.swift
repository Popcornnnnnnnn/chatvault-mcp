// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import AppKit
import SwiftUI

@main
struct Workbench {
    @MainActor static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if args == ["--build-info"] {
            FileHandle.standardOutput.write(Data(DeskBuild.info.pretty.utf8))
            return
        }
        if args == ["--window-status"] {
            FileHandle.standardOutput.write(Data(WindowSurvey.observe().pretty.utf8))
            return
        }
        let app = NSApplication.shared
        if args.count == 2 && args[0] == "--verify-ui" {
            app.setActivationPolicy(.prohibited)
            Task { @MainActor in
                do {
                    try await Verification.run(directory: URL(fileURLWithPath: args[1], isDirectory: true))
                    exit(EXIT_SUCCESS)
                } catch {
                    let code = (error as? DeskFailure)?.code ?? "verification_failed"
                    FileHandle.standardError.write(Data("Desktop check stopped (\(code))\n".utf8))
                    exit(EXIT_FAILURE)
                }
            }
            app.run()
            return
        }
        guard args.isEmpty, isatty(STDIN_FILENO) == 0, isatty(STDOUT_FILENO) == 0 else {
            FileHandle.standardError.write(Data("Start the window with chatvault-mcp companion desktop.\n".utf8))
            exit(EXIT_FAILURE)
        }
        app.setActivationPolicy(.regular)
        let delegate = DesktopApplication()
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}

// Menus and shortcuts operate on the same model as the visible buttons.
@MainActor
final class Commands: NSObject {
    let model: DeskModel
    init(_ model: DeskModel) { self.model = model }

    func build(_ title: String) -> NSMenu {
        let m = model
        let menu = NSMenu(title: title)
        func submenu(_ name: String) -> NSMenu {
            let item = NSMenuItem(title: name, action: nil, keyEquivalent: "")
            let sub = NSMenu(title: name)
            item.submenu = sub
            menu.addItem(item)
            return sub
        }
        let primary = submenu(title)
        primary.addItem(
            withTitle: m.t("关于与维护", "About and maintenance"), action: #selector(maintenance), keyEquivalent: ""
        ).target = self
        primary.addItem(.separator())
        let lock = primary.addItem(withTitle: m.t("锁定视图", "Lock view"), action: #selector(lockView), keyEquivalent: "l")
        lock.keyEquivalentModifierMask = [.command, .shift]
        lock.target = self
        primary.addItem(
            withTitle: m.t("退出", "Quit") + " " + title, action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q")
        let edit = submenu(m.t("编辑", "Edit"))
        for (name, key, action) in [
            (m.t("撤销", "Undo"), "z", "undo:"), (m.t("剪切", "Cut"), "x", "cut:"), (m.t("复制", "Copy"), "c", "copy:"),
            (m.t("粘贴", "Paste"), "v", "paste:"), (m.t("全选", "Select All"), "a", "selectAll:"),
        ] {
            edit.addItem(withTitle: name, action: NSSelectorFromString(action), keyEquivalent: key)
        }
        let pages = submenu(m.t("视图", "View"))
        for (i, tab) in SectionID.allCases.enumerated() {
            let item = pages.addItem(
                withTitle: tab.name(m.zh), action: #selector(selectPage(_:)),
                keyEquivalent: tab == .settings ? "," : String(i + 1))
            item.tag = i
            item.target = self
        }
        pages.addItem(.separator())
        pages.addItem(withTitle: m.t("切换账号", "Switch workspace"), action: #selector(choose), keyEquivalent: "0")
            .target = self
        let window = submenu(m.t("窗口", "Window"))
        window.addItem(
            withTitle: m.t("最小化", "Minimize"), action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        window.addItem(withTitle: m.t("关闭", "Close"), action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        return menu
    }
    @objc func maintenance() { model.showMaintenance() }
    @objc func lockView() { model.lock() }
    @objc func choose() {
        guard !model.busy, !model.locked, !model.modal, model.data != .null else { return }
        model.panel = .profiles
    }
    @objc func selectPage(_ sender: NSMenuItem) {
        guard !model.busy, !model.locked, !model.modal, model.data != .null,
            SectionID.allCases.indices.contains(sender.tag)
        else { return }
        model.switchSection(SectionID.allCases[sender.tag])
    }
}

@MainActor
final class DesktopApplication: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let model = DeskModel()
    private lazy var commands = Commands(model)
    private var window: NSWindow?
    private var reader: NSWindow?
    private var status: NSStatusItem?
    private var check: Task<Void, Never>?
    func applicationDidFinishLaunching(_ notification: Notification) {
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1140, height: 775),
            styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.contentMinSize = NSSize(width: 1000, height: 680)
        window.isReleasedWhenClosed = false
        window.isRestorable = false
        let container = NSView(frame: NSRect(x: 0, y: 0, width: 1140, height: 775))
        window.contentView = container
        let host = NSHostingView(rootView: DeskRoot(model: model))
        host.frame = container.bounds
        host.autoresizingMask = [.width, .height]
        container.addSubview(host)
        window.delegate = self
        self.window = window
        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        status?.button?.target = self
        status?.button?.action = #selector(show)
        model.updateMenu = { [weak self] title in self?.update(title) }
        model.separateReader = { [weak self] data in self?.document(data) }
        model.closeReader = { [weak self] in
            self?.reader?.close()
            self?.reader = nil
        }
        update("ChatVault MCP")
        window.center()
        show()
        let center = NSWorkspace.shared.notificationCenter
        for name in [NSWorkspace.screensDidSleepNotification, NSWorkspace.sessionDidResignActiveNotification] {
            center.addObserver(self, selector: #selector(secure), name: name, object: nil)
        }
        model.run { [weak self] in try await self?.model.start() }
        check = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 3_000_000_000) } catch { return }
                await self?.model.checkAccess()
            }
        }
    }
    private func update(_ title: String) {
        let label = String(title.prefix(80))
        window?.title = label
        NSApp.mainMenu = commands.build(label)
        status?.button?.title = label.count > 28 ? label.prefix(27) + "…" : label
        status?.button?.setAccessibilityLabel(label)
        status?.button?.toolTip = label
    }
    @objc private func secure() { model.lock() }
    @objc private func show() {
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }
    private func document(_ data: Value) {
        reader?.close()
        let page = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 540, height: 640),
            styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        page.isReleasedWhenClosed = false
        page.isRestorable = false
        page.title = model.t("离线阅读", "Offline reader")
        page.contentView = NSHostingView(
            rootView: ArticleView(document: data, zh: model.zh).preferredColorScheme(model.theme))
        reader = page
        page.center()
        page.makeKeyAndOrderFront(nil)
    }
    func applicationDidResignActive(_ notification: Notification) { secure() }
    func windowDidMiniaturize(_ notification: Notification) { secure() }
    func windowWillClose(_ notification: Notification) {
        if notification.object as? NSWindow === window {
            check?.cancel()
            model.lock()
            NSApp.terminate(nil)
        }
    }
    func applicationWillTerminate(_ notification: Notification) {
        check?.cancel()
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        if let status { NSStatusBar.system.removeStatusItem(status) }
    }
}
