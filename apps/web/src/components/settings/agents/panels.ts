import type { ComponentType } from "react";

/** 技能 / 记忆 / 本能三个页签的统一契约（各并行分支实现的默认导出）。
 *  分支独立构建时由 settings/Agent{Skills,Memory,Instincts}Panel 占位文件满足。 */
export type AgentDetailPanel = ComponentType<{ agentId: string }>;

export type AgentHomeProps = {
  agentId: string;
  /** 从该智能体名下开新对话；可选预填文本（快捷任务），由调用方决定如何注入草稿。 */
  onNew: () => void;
  /** 快捷任务预填（可编辑草稿）；可选。 */
  onQuickTask?: (text: string) => void;
};
export type AgentHomeComponent = ComponentType<AgentHomeProps>;
