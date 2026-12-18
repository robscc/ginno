"use client";

// ⚠️ 集成占位（feat/agent13-settings 分支）。「技能」页签由并行分支实现；本分支
// 只约定接口：默认导出，props { agentId: string }。集成时用真实分支的同名文件
// 整体替换本文件，调用方 agents/AgentDetail.tsx 无需改动。
// 构建期接口校验：AgentDetailPanel 契约（见 agents/panels.ts）。

import { useTranslations } from "next-intl";
import type { AgentDetailPanel } from "./agents/panels";

export default function AgentSkillsPanel({ agentId }: { agentId: string }) {
  const t = useTranslations("settings.agents.dir.overview");
  return (
    <div
      data-agent-panel="skills"
      data-agent-id={agentId}
      role="note"
      className="rounded-lg border border-dashed border-line px-4 py-6 text-sm text-muted"
    >
      {t("placeholderNote", { name: "AgentSkillsPanel" })}
    </div>
  );
}

const _typecheck: AgentDetailPanel = AgentSkillsPanel;
void _typecheck;
