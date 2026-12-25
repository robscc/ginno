import type { AgentConfig } from "@/lib/types";
import { identityDraftOf } from "@/lib/agents/agentDirectory";
import type { ComponentType } from "react";

/** 技能 / 记忆 / 本能三个页签的统一契约（各并行分支实现的默认导出）。
 *  分支独立构建时由 settings/Agent{Skills,Memory,Instincts}Panel 占位文件满足。 */
export type AgentPanelProps = {
  agentId: string;
  onDirtyChange?: (dirty: boolean) => void;
  onAgentSaved?: (agentId: string) => void;
  onLeave?: (action: () => void) => void;
  readOnly?: boolean;
};
export type AgentDetailPanel = ComponentType<AgentPanelProps>;

// 主表单会全量提交这些字段。只有确认它们仍与草稿起点一致，才可跟进独立面板的版本。
export function canAdvanceRevision(base: AgentConfig, latest: AgentConfig) {
  const fields = (a: AgentConfig) => JSON.stringify([
    identityDraftOf(a), a.tools_allow ?? [], a.connectors_deny ?? [],
    Object.keys(a.subagent_models ?? {}).sort().map(key => {
      const binding = a.subagent_models![key];
      return [key, binding.provider, binding.model];
    }),
  ]);
  return latest.id === base.id && !latest.archived && !latest.archived_at &&
    (latest.revision ?? 0) > (base.revision ?? 0) && fields(base) === fields(latest);
}

export type AgentHomeProps = {
  agentId: string;
  /** 从该智能体名下开新对话；可选预填文本（快捷任务），由调用方决定如何注入草稿。 */
  onNew: () => void;
  /** 快捷任务预填（可编辑草稿）；可选。 */
  onQuickTask?: (text: string) => void;
};
export type AgentHomeComponent = ComponentType<AgentHomeProps>;
