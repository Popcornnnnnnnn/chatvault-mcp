// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Foundation

extension DeskModel {
    func checkName(_ id: String) -> String {
        switch id {
        case "package": return t("安装元数据", "Package metadata")
        case "python": return t("Python 运行环境", "Python runtime")
        case "search": return t("SQLite 全文检索", "SQLite full-text search")
        case "workspace": return t("本地登记与工作区", "Registration and workspace")
        case "desktop": return t("桌面工作台版本", "Desktop version")
        default: return id
        }
    }

    func healthTone(_ state: String) -> String {
        switch state {
        case "ready": return "jade"
        case "warning": return "amber"
        default: return "rose"
        }
    }
    func healthLabel(_ state: String) -> String {
        switch state {
        case "ready": return t("检查通过", "Ready")
        case "warning": return t("需要注意", "Check details")
        default: return t("启动受阻", "Startup blocked")
        }
    }
    func advice(_ code: String, _ section: String) -> String {
        switch code {
        case "version_mismatch", "metadata_missing":
            return section == "desktop"
                ? t("使用与后端版本一致的桌面程序。", "Use a desktop build matching the backend.")
                : t("核对当前解释器和已安装包的版本。", "Check the selected interpreter and installed package version.")
        case "disabled", "permission_denied":
            return t("由所有者检查读取和事件权限。", "Ask the owner to check read and event access.")
        case "wrong_login", "wrong_workspace", "stale_login":
            return t("重新选择与此工作区绑定的登录代次。", "Choose the login generation bound to this workspace.")
        case "stale_registration", "disconnected", "logged_out", "stale_events":
            return t("需要新的完整本地登记信息。", "Supply a fresh, complete local registration.")
        case "unsupported_store":
            return t(
                "此工作区的数据库版本不受支持。请核对应用版本并保留原始文件。",
                "Unsupported database version. Check the app version and preserve the original files.")
        case "store_busy", "store_changed":
            return t("请在本地写入完成后重试，保留数据库日志文件。", "Retry when local writes finish. Keep the database journals.")
        case "unsupported_protocol", "unsupported_build", "companion_unavailable":
            return t("核对本地辅助程序和登记的构建版本。", "Check the helper and registered build.")
        default:
            return t("运行本地诊断命令查看组件状态。", "Run maintenance diagnose to check local components.")
        }
    }

    func cacheName(_ kind: String) -> String {
        kind == "release" ? t("版本检查记录", "Release metadata") : t("Vision OCR 编译缓存", "Compiled Vision OCR helper")
    }

    func cacheSize(_ row: Value) -> String {
        let count = row["files"].int
        let bytes = Int64(row["bytes"].int).formatted(
            .byteCount(style: .file).locale(Locale(identifier: zh ? "zh_CN" : "en_US")))
        return t("\(count) 个文件", "\(count) " + (count == 1 ? "file" : "files")) + " · " + bytes
    }

    func cacheLabel(_ state: String) -> String {
        switch state {
        case "missing": return t("暂无缓存", "Empty")
        case "protected": return t("无法核实文件归属，已保留", "Ownership unverified. Kept in place.")
        case "busy": return t("缓存正在使用中", "In use")
        default: return t("无法安全清理", "Cleanup unavailable")
        }
    }

    func releaseLabel(_ state: String) -> String {
        switch state {
        case "available": return t("检查结果显示有更新版本。", "This check found a newer release.")
        case "current": return t("运行版本与检查记录一致。", "The running version matches the checked release.")
        case "ahead": return t("运行版本高于检查记录中的版本。", "The running version is newer than the checked release.")
        case "stale": return t("记录已过期或时间不可信。请重新检查。", "The cached result is old or its time is invalid. Check again.")
        case "invalid_cache": return t("无法核实本地版本记录。", "Release metadata could not be verified.")
        default: return t("暂无可用的版本检查记录。", "No release check is on file.")
        }
    }
}
