// ⌘K 搜索的范围与来源（agent 方案 v1.3 P01-03「搜索与远端」）。
//
// 默认范围是「个人」：与侧栏同一可见性（sessionVisibility——团队与定时任务子树
// 整类不进搜索）。用户显式切到「跨空间」后，团队主会话 / 团队成员会话进入结果，
// 定时任务等影子子树仍然不进。同名结果按来源（个人 / 远端 / 团队）分组、逐行带
// 短 ID 区分；孤儿子会话（父已删）落在个人组且只出现一次。

import type { AgentConfig, SessionMeta, Team } from "@/lib/types";
import { hiddenSessionIds } from "@/lib/sessionVisibility";

export type SearchScope = "personal" | "all";
export type SearchSource = "personal" | "remote" | "team";

export const SEARCH_SCOPES: readonly SearchScope[] = ["personal", "all"];

function treeHidden(sessions: readonly SessionMeta[]): Set<string> {
  return hiddenSessionIds([...sessions]);
}

/** 当前范围下不可见的会话 id。 */
export function scopeHiddenIds(sessions: readonly SessionMeta[], scope: SearchScope): Set<string> {
  const hidden = treeHidden(sessions);
  if (scope === "personal") return hidden;
  // 跨空间：团队主会话与成员会话可见；影子（scheduled）子树继续隐藏。
  const visibleTeam = new Set(
    sessions.filter((s) => s.type === "team" || s.type === "team-member").map((s) => s.id),
  );
  return new Set([...hidden].filter((id) => !visibleTeam.has(id)));
}

export function sessionSource(s: Pick<SessionMeta, "type" | "remote_peer">): SearchSource {
  if (s.type === "team" || s.type === "team-member") return "team";
  if (typeof s.remote_peer === "string" && s.remote_peer.length > 0) return "remote";
  return "personal";
}

export interface SearchGroups {
  personal: SessionMeta[];
  remote: SessionMeta[];
  team: SessionMeta[];
}

/** 孤儿子会话：父会话已不在列表里。个人范围内它仍可定位（与 AppShell 顶层回退
 *  同一规则），落在个人组且只出现一次。 */
export function isOrphan(s: SessionMeta, sessions: readonly SessionMeta[]): boolean {
  if (!s.parent_session_id) return false;
  return !sessions.some((x) => x.id === s.parent_session_id);
}

/** 按 id 去重后按来源分组，组内保持输入顺序（最近优先）。 */
export function partitionBySource(sessions: readonly SessionMeta[]): SearchGroups {
  const out: SearchGroups = { personal: [], remote: [], team: [] };
  const seen = new Set<string>();
  for (const s of sessions) {
    if (!s.id || seen.has(s.id)) continue;
    seen.add(s.id);
    out[sessionSource(s)].push(s);
  }
  return out;
}

/** 逐行的来源说明：所属空间 + 角色名或远端节点（与显示验收一致）。 */
export function sessionSourceText(
  s: SessionMeta,
  agents: readonly AgentConfig[],
  teams: readonly Team[],
): { space: "personal" | "remote" | "team"; who: string; team?: Team } {
  const source = sessionSource(s);
  const team = teams.find((t) => t.main_session_id === s.id || t.members.some((m) => m.session_id === s.id));
  if (source === "team") return { space: "team", who: team?.name ?? "", team };
  if (source === "remote") return { space: "remote", who: s.remote_peer_name || s.remote_peer || "" };
  return { space: "personal", who: agents.find((a) => a.id === s.agent_id)?.name ?? "" };
}

export function shortSessionId(id: string): string {
  return (id || "").slice(0, 8);
}
