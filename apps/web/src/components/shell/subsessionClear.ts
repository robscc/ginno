import type { SessionMeta } from "@/lib/types";
import { subagentSessionBucket } from "@/components/chat/blocks/types";

/** 子会话的「已结束」口径（与侧栏分桶、服务端 clear 端点同一判据）：
 *  subagent 看 subagent.status（done / failed / stopped 终态；running / waiting /
 *  summarizing 非终态），delegation 看 stop_reason（空或 running 非终态）。 */
export function isFinishedSubsession(s: SessionMeta): boolean {
  if (s.type !== "subagent" && s.type !== "delegation") return false;
  return subagentSessionBucket(s) !== "running";
}

/** 整棵后代子树是否都已结束（有未结束后代时整体保留，不误杀运行中的孙代）。 */
function subtreeFinished(
  s: SessionMeta,
  childrenOf: Map<string, SessionMeta[]>,
  seen: Set<string>,
): boolean {
  if (!isFinishedSubsession(s)) return false;
  for (const kid of childrenOf.get(s.id) ?? []) {
    if (seen.has(kid.id)) continue;
    seen.add(kid.id);
    if (!subtreeFinished(kid, childrenOf, seen)) return false;
  }
  return true;
}

export interface ClearableSubsessions {
  /** 可直接提交给「清除已结束子会话」端点的直接子会话 id（终态且后代皆终态）。 */
  ids: string[];
  /** 将被保留的直接子会话数（未结束，或仍有未结束后代）。 */
  kept: number;
}

/** 计算某个父行下可一键清除的已结束子会话（成功 / 失败 / 已停止 / 委托
 *  成功·失败·超时都算结束；运行中 / 等待中 / 压缩中一律保留）。 */
export function clearableSubsessions(
  directChildren: SessionMeta[],
  childrenOf: Map<string, SessionMeta[]>,
): ClearableSubsessions {
  const ids: string[] = [];
  for (const child of directChildren) {
    if (!isFinishedSubsession(child)) continue;
    if (subtreeFinished(child, childrenOf, new Set([child.id]))) ids.push(child.id);
  }
  return { ids, kept: directChildren.length - ids.length };
}
