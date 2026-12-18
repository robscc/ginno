// 新建会话的目标智能体解析（agent 产品方案 v1.3 P02「目标优先级」）：
//   本次显式选择 > 入口指定的草稿人（侧栏组 ＋ / 组名进入）> 用户默认 > 首个可用。
// 远端 peer 目标（peer:<slug>）不走本地 agent，返回 null 由调用方另行处理。
// 纯函数：useModelPick / useComposerSend / AgentChips 共用同一解析，避免三处漂移。
import { parsePeerTarget } from "@/components/chat/stream/peerTarget";

export interface DraftTargetSource {
  /** composer 暂选目标（chip 点击）；peer:<slug> 表示远端节点。 */
  target: string | null;
  /** 入口指定的草稿人（侧栏某人的 ＋）。 */
  draftAgentId: string | null;
  agents: Array<{ id: string; is_default?: boolean }>;
}

export function localTargetOf(target: string | null): string | null {
  if (!target || parsePeerTarget(target)) return null;
  return target;
}

/** 返回本地 agent id；远端目标或无可用角色时为 null。 */
export function resolveDraftAgentId(src: DraftTargetSource): string | null {
  const explicit = localTargetOf(src.target);
  if (explicit) return explicit;
  if (src.draftAgentId) return src.draftAgentId;
  const def = src.agents.find((a) => a.is_default);
  return def?.id ?? src.agents[0]?.id ?? null;
}
