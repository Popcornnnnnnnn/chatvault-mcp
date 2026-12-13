// Copyright (C) 2026 wechat-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import Foundation

extension DeskModel {
    func label(_ key: String) -> String {
        if let names = labels[key] { return zh ? names.0 : names.1 }
        return key.replacingOccurrences(of: "_", with: " ").capitalized
    }

    func issue(_ key: String) -> String {
        let message: String
        switch key {
        case "updates_disabled":
            message = t("当前未允许检查公开版本。", "Public update checks are disabled.")
        case "update_unavailable", "invalid_release", "wrong_project":
            message = t("无法核实新版本。先前记录已保留。", "The release could not be verified. Previous information was kept.")
        case "confirmation_expired", "cache_changed", "protected", "missing", "busy":
            message = t("缓存已变化、受保护或暂时忙。请重新检查并核对。", "The cache changed, is protected or is busy. Inspect it again.")
        case "cleanup_incomplete":
            message = t(
                "清理未能完成，请保留缓存目录并检查本地状态。", "Cleanup was incomplete. Keep the cache folder and check local state.")
        case "invalid_sites":
            message = t("每行输入域名及处理方式，最多 128 个不同站点。", "Enter a domain and route per line for up to 128 distinct sites.")
        case "view_changed", "stale_revision", "stale_preview", "scope_changed", "stale_grant":
            message = t("内容或权限已更改，请刷新并重新核对。", "The selection or grant changed. Refresh and review it again.")
        case "unchanged":
            message = t("没有需要保存的更改。", "There are no changes to save.")
        case "invalid_link":
            message = t("请使用带完整域名的 HTTP 或 HTTPS 链接。", "Use an HTTP or HTTPS address with an exact domain.")
        case "preview_expired":
            message = t("确认已过期，请重新预览。", "This confirmation expired. Review the change again.")
        case "forward_denied", "alerts_paused":
            message = t("请先核对来源、目标、类型和静音设置。", "Check the source, destination, type and quiet hours first.")
        case "invalid_input":
            message = t("请检查必填项、时间范围、模板和表达式。", "Check the required fields, time range, templates and expressions.")
        case "invalid_or_unavailable":
            message = t("请检查输入格式和必填项。", "Check required fields and input formats.")
        case "no_eligible_instance", "stale_login", "disabled", "permission_denied", "actor_unavailable":
            message = t("此账号当前不可用，请检查授权和登录代次。", "Check account permissions and the selected login generation.")
        default: message = t("操作未完成。", "The operation did not complete.")
        }
        return message + "  ·  " + key
    }
}

private let labels: [String: (String, String)] = [
    "all": ("全部", "All"), "group": ("群聊", "Groups"), "dm": ("私聊", "Direct messages"), "person": ("联系人", "Contact"),
    "text": ("文字", "Text"), "mention": ("提及我", "Mention me"), "tap": ("拍一拍", "Tap"), "file": ("文件", "File"),
    "voice": ("语音", "Voice"), "image": ("图片", "Image"), "video": ("视频", "Video"), "sticker": ("动图", "Sticker"),
    "location": ("位置", "Location"), "card": ("名片", "Contact card"), "applet": ("小程序", "Mini program"),
    "music": ("音乐", "Music"), "bundle": ("合并转发", "Bundle"), "quote": ("引用", "Quote"), "link": ("链接", "Link"),
    "channel": ("视频号", "Channel"), "unknown": ("未知", "Unknown"), "any": ("任意", "Any"), "contains": ("包含", "Contains"),
    "prefix": ("开头是", "Starts with"), "regex": ("正则表达式", "Regex"), "exact": ("完全一致", "Exact"),
    "sequential": ("按顺序", "Sequential"), "random": ("随机", "Random"), "immediate": ("立即", "Immediate"),
    "fixed": ("固定", "Fixed"), "keep": ("保留", "Keep"), "collapse": ("合并", "Collapse"), "remove": ("移除", "Remove"),
    "create": ("新建规则", "New rule"), "assign": ("修改范围", "Change scope"), "edit": ("编辑规则", "Edit rule"),
    "share": ("共享规则", "Share rule"), "split": ("拆分规则", "Split rule"), "clone": ("复制为独立规则", "Clone rule"),
    "reorder": ("调整优先级", "Reorder rules"), "undo": ("恢复上次移除", "Undo last removal"),
    "enable": ("切换规则状态", "Change rule status"), "clear": ("清理记录", "Clear records"),
    "hide": ("临时隐藏", "Hide temporarily"),
    "unhide": ("取消隐藏", "Unhide"), "settings": ("修改设置", "Update settings"),
    "reset_appearance": ("恢复外观默认值", "Reset appearance"),
    "repeat": ("原会话复读", "Repeat here"), "forward_voice": ("转发语音", "Forward voice"),
    "forward_recall": ("转发本地记录", "Forward local record"), "forward_payment": ("转发到账提醒", "Forward payment alert"),
    "payment_notice": ("无金额提醒", "Amount-free notice"), "rule": ("规则", "Rule"),
    "received": ("已收款", "Received"), "packet": ("红包", "Red packet"), "transfer": ("转账", "Transfer"),
    "expired": ("已过期", "Expired"), "returned": ("已退回", "Returned"), "arrival": ("新到账提示", "Arrival"),
    "outcome": ("结果", "Outcome"), "departure": ("成员离开", "Departure"), "recall": ("撤回提醒", "Recall"),
    "missing_snapshot": ("快照缺失", "Snapshot missing"), "notice_only": ("仅有提示", "Notice only"),
    "retained": ("已保留", "Retained"), "observed": ("已观察", "Observed"), "hidden": ("已隐藏", "Hidden"),
    "owner": ("群主", "Owner"), "admin": ("管理员", "Admin"), "member": ("成员", "Member"),
    "light": ("浅色", "Light"), "dark": ("深色", "Dark"), "system": ("跟随系统", "System"),
    "zh": ("简体中文", "简体中文"), "en": ("English", "English"), "circle": ("圆形", "Circle"), "rounded": ("圆角", "Rounded"),
    "square": ("方形", "Square"), "top": ("顶部", "Top"), "bottom": ("底部", "Bottom"), "inline": ("按时间", "By time"),
    "jade": ("翠绿", "Jade"), "blue": ("蓝", "Blue"), "violet": ("紫", "Violet"), "amber": ("琥珀", "Amber"),
    "rose": ("玫红", "Rose"), "slate": ("灰蓝", "Slate"), "search": ("搜索", "Search"), "games": ("游戏", "Games"),
    "channels": ("视频号", "Channels"), "programs": ("小程序", "Mini programs"),
    "browser": ("默认浏览器", "Default browser"), "window": ("独立窗口", "Separate window"),
    "side": ("侧边阅读", "Side panel"), "website": ("网站", "Website"), "article": ("文章", "Article"),
    "view_changed": ("授权或数据已更改", "View changed"), "awaiting_readback": ("等待核对", "Awaiting readback"),
    "evidence_mismatch": ("证据不一致", "Evidence mismatch"), "stale_grant": ("原授权已失效", "Grant no longer valid"),
    "unsafe_rendered_text": ("回复模板展开后含敏感内容", "Reply contains sensitive text"),
    "source_not_retained": ("未授权保留原文", "Source text unavailable"), "friend_required": ("需要好友关系", "Friend required"),
    "clock_regression": ("时钟回退", "Clock moved back"), "schedule_saturated": ("超过时间上限", "Schedule full"),
    "source_deleted": ("原记录已删除", "Source removed"), "source_changed": ("内容已更改", "Source changed"),
    "media_changed": ("媒体已更改", "Media changed"), "media_required": ("需要媒体授权", "Media grant required"),
    "language": ("语言", "Language"), "theme": ("主题", "Theme"), "menu_title": ("菜单标题", "Menu title"),
    "status_prefix": ("状态前缀", "Status prefix"), "avatar": ("头像", "Avatar"), "timestamps": ("消息时间", "Timestamps"),
    "pins": ("置顶位置", "Pinned position"), "navigation": ("发现入口", "Discover"), "pinned": ("置顶会话", "Pinned chats"),
    "classifications": ("内容分类", "Post labels"), "hide_ads": ("隐藏广告", "Hide ads"),
    "hide_enterprise": ("隐藏企业动态", "Hide enterprise"),
    "mute_chat": ("聊天静音", "Mute chat"), "mute_moments": ("朋友圈静音", "Mute Moments"),
    "recall_color": ("撤回颜色", "Recall color"), "badges": ("徽章", "Badges"), "hints": ("提示", "Hints"),
    "sender_template": ("发送者模板", "Sender template"), "menu_template": ("菜单模板", "Menu template"),
    "enabled": ("启用状态", "Enabled"), "direct": ("私聊", "Direct"), "groups": ("群聊", "Groups"),
    "allow": ("允许列表", "Allow list"), "deny": ("排除列表", "Deny list"), "kinds": ("类型", "Types"), "own": ("自己", "Own"),
    "others": ("他人", "Others"), "mask": ("遮盖内容", "Mask"), "notify": ("提醒", "Notify"),
    "notice": ("提醒模板", "Alert template"),
    "forwards": ("转发授权", "Forwarding"), "pause_until": ("暂停时间", "Pause"), "default": ("默认", "Default"),
    "overrides": ("单独设置", "Overrides"), "timezone": ("时区", "Time zone"), "delay": ("延迟", "Delay"),
    "interval": ("间隔", "Interval"), "window_hours": ("生效时段", "Active hours"), "exclude": ("排除", "Exclusions"),
    "peers": ("会话", "Chats"), "sites": ("站点规则", "Sites"),
    "decisions": ("决策记录", "Decisions"), "payments": ("收款记录", "Payments"), "recalls": ("撤回记录", "Recalls"),
    "departures": ("离群提醒", "Departure alerts"), "appearance": ("外观", "Appearance"), "routes": ("链接处理", "Link routing"),
    "schedule": ("时间与排除项", "Timing and exclusions"),
    "queued": ("待演练", "Queued"), "simulated": ("已核验演练", "Verified simulation"), "blocked": ("已阻止", "Blocked"),
    "pending": ("等待", "Pending"), "skipped": ("已跳过", "Skipped"), "retired": ("已清理", "Retired"),
    "local_only": ("仅记录", "Recorded locally"), "preview": ("试算", "Preview"), "matched": ("匹配", "Matched"),
    "excluded": ("已排除", "Excluded"), "no_match": ("未匹配", "No match"), "loop_prevented": ("防止循环", "Loop prevented"),
    "outside_window": ("不在时段内", "Outside window"), "readback_verified": ("回读一致", "Readback verified"),
    "part_verified": ("分段已核对", "Part verified"), "reserved": ("等待证据", "Evidence pending"),
    "awaiting_step": ("等待操作", "Awaiting action"), "ad": ("广告", "Ad"), "enterprise": ("企业", "Enterprise"),
]
