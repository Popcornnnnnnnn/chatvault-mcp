// Copyright (C) 2026 chatvault-mcp contributors
// SPDX-License-Identifier: GPL-3.0-or-later

import SwiftUI

enum GuideStep: Int, CaseIterable {
    case overview, messages, rule
}

struct GuideCard: View {
    @EnvironmentObject var m: DeskModel
    let step: GuideStep
    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Glyph(name: icon, size: 32)
            VStack(alignment: .leading, spacing: 5) {
                HStack(spacing: 8) {
                    Text(m.guideTitle(step)).font(.system(size: 13, weight: .semibold))
                    Text(m.guideProgress(step)).captionStyle()
                    Chip(m.t("仅本地演示", "Local demo"), "jade", icon: "lock.shield")
                }
                Text(m.guideBody(step)).font(.system(size: 12)).foregroundStyle(Ink.muted).fixedSize(
                    horizontal: false, vertical: true)
                Text(m.guideScope).font(.system(size: 11, weight: .medium)).foregroundStyle(Ink.accent)
            }
            Spacer(minLength: 12)
            HStack(spacing: 8) {
                if step != .overview {
                    Button(m.t("上一步", "Back")) { m.guideBack() }.buttonStyle(ActionStyle())
                }
                Button(m.guideAction(step)) { m.guideAdvance() }.buttonStyle(ActionStyle(primary: true))
                Button {
                    m.dismissGuide()
                } label: {
                    Image(systemName: "xmark").font(.system(size: 11, weight: .semibold)).foregroundStyle(Ink.muted)
                        .frame(width: 28, height: 28).contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityLabel(m.t("关闭导览", "Dismiss guide"))
                    .help(m.t("关闭导览", "Dismiss guide"))
            }.padding(.top, 1)
        }
        .padding(.horizontal, 24).padding(.vertical, 9)
        .background(Ink.selected.opacity(0.55))
    }
    private var icon: String {
        switch step {
        case .overview: return "sparkles"
        case .messages: return "bubble.left.and.bubble.right"
        case .rule: return "slider.horizontal.3"
        }
    }
}

extension DeskModel {
    var guideSampleText: String { "Can you share the release checklist?" }

    func openGuide() {
        guard demo, data != .null, !locked else { return }
        if guideStep == nil { guideStep = .overview }
    }
    func dismissGuide() { guideStep = nil }
    func guideAdvance() {
        guard demo else { return }
        switch guideStep {
        case .overview:
            switchSection(.inbox)
            guideStep = .messages
        case .messages:
            switchSection(.rules)
            if rows.contains(where: { $0.id == "launch" }) { focusedRule = "launch" }
            guideStep = .rule
        case .rule, .none:
            guideStep = nil
        }
    }
    func guideBack() {
        guard demo else { return }
        switch guideStep {
        case .messages:
            switchSection(.rules)
            guideStep = .overview
        case .rule:
            switchSection(.inbox)
            guideStep = .messages
        default:
            break
        }
    }
    func guideTitle(_ step: GuideStep) -> String {
        switch step {
        case .overview: return t("快速了解一下", "Take a quick look around")
        case .messages: return t("查看合成会话", "Explore a sample conversation")
        case .rule: return t("预览回复规则", "Preview a reply rule")
        }
    }
    func guideProgress(_ step: GuideStep) -> String {
        let count = GuideStep.allCases.count
        return t("第 \(step.rawValue + 1) 步，共 \(count) 步", "Step \(step.rawValue + 1) of \(count)")
    }
    func guideBody(_ step: GuideStep) -> String {
        switch step {
        case .overview:
            return t(
                "此工作台是使用合成会话的本地演示，不连接微信，也不会发送消息。",
                "This workspace is a local demo with synthetic chats. It does not connect to Weixin or send messages.")
        case .messages:
            return t(
                "在“消息”中打开会话，查看示例消息、撤回和提醒。所有内容仅保存在此演示中。",
                "Open a chat in Messages to inspect sample messages, recalls and alerts. Everything stays in this demo.")
        case .rule:
            return t(
                "下方已填入示例消息。点“试算本条”预览已停用的“发布清单”回复，不会保存或发送。",
                "The sample message is filled in below. Choose Test rule to preview the disabled Launch checklist reply. Nothing is saved or sent.")
        }
    }
    func guideAction(_ step: GuideStep) -> String {
        switch step {
        case .overview: return t("查看消息", "Explore messages")
        case .messages: return t("预览回复规则", "Preview a reply rule")
        case .rule: return t("完成", "Done")
        }
    }
    var guideScope: String {
        t("仅限演示 · 本地合成数据 · 不对外发送", "Demo only · Local synthetic data · Nothing sent externally")
    }
}
