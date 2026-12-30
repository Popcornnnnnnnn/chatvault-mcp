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
                }
                Text(m.guideBody(step)).font(.system(size: 12)).foregroundStyle(Ink.muted).fixedSize(
                    horizontal: false, vertical: true)
            }
            Spacer(minLength: 12)
            HStack(spacing: 8) {
                if step != .overview {
                    Button(m.t("上一步", "Back")) { m.guideBack() }.buttonStyle(ActionStyle())
                }
                Button(m.guideAction(step)) { m.guideAdvance() }.buttonStyle(ActionStyle(primary: step != .rule))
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
    var guideSampleText: String { t("能发一下发布清单吗？", "Can you share the release checklist?") }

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
            guard rows.contains(where: { $0.id == "launch" }) else { return }
            focusedRule = "launch"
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
        case .overview: return t("体验本地演示", "Take a quick look around")
        case .messages: return t("查看示例消息", "Explore sample messages")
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
                "这里使用本地示例数据，不连接微信，也不会发送消息。",
                "This demo uses sample chats. It does not connect to Weixin or send messages.")
        case .messages:
            if data["inbox"].items.isEmpty {
                return t("点“载入示例”添加本地示例消息。", "Choose Load samples to add local examples to Messages.")
            }
            return t(
                "在“消息”中按会话筛选，查看发送者、消息类型和时间。",
                "Filter Messages by chat to see the sender, message type and time.")
        case .rule:
            return t(
                "点击下方的“试算本条”，预览示例消息的回复。试算不会保存或发送消息。",
                "Choose Test rule to preview the reply to this sample message without saving or sending it.")
        }
    }
    func guideAction(_ step: GuideStep) -> String {
        switch step {
        case .overview: return t("查看消息", "Explore messages")
        case .messages: return t("预览回复规则", "Preview a reply rule")
        case .rule: return t("完成", "Done")
        }
    }
}
