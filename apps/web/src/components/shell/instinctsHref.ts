// 侧栏「本能」入口的深链（agent 方案 P12 本能管理入口）：
// - 个人空间：带当前智能体（当前会话的绑定身份，否则首页草稿的目标人），
//   本能页据此只展示本人的规则；
// - 团队空间：带 `team=1`，由本能页先列**团队成员**让人选（团队没有公共本能，
//   只能进某个成员的个人管理页）；
// - 无当前人：不带参数，由本能页请求选择。
export function instinctsHref(opts: {
  agentId: string | null | undefined;
  onTeam: boolean;
}): string {
  if (opts.onTeam) return "/instincts?team=1";
  const id = opts.agentId;
  return id ? `/instincts?agent_id=${encodeURIComponent(id)}` : "/instincts";
}

export interface TeamMemberGroup {
  team_id: string;
  team_name: string;
  members: Array<{ agent_id: string; display_name: string }>;
}

/** 团队入口的可选成员：只列未归档团队的成员，按 agent_id 去重（同名成员只出现一次）。
 *  没有任何成员 → 空数组（页面提示先添加成员，不回退到全部角色）。 */
export function teamMemberCandidates(
  teams: Array<{
    id: string;
    name: string;
    archived?: boolean;
    members?: Array<{ agent_id?: string; display_name?: string }> | null;
  }>,
): TeamMemberGroup[] {
  const seen = new Set<string>();
  const out: TeamMemberGroup[] = [];
  for (const team of teams ?? []) {
    if (team.archived) continue;
    const members: TeamMemberGroup["members"] = [];
    for (const m of team.members ?? []) {
      const id = m?.agent_id ?? "";
      if (!id || seen.has(id)) continue;
      seen.add(id);
      members.push({ agent_id: id, display_name: m?.display_name || id });
    }
    if (members.length) out.push({ team_id: team.id, team_name: team.name, members });
  }
  return out;
}
