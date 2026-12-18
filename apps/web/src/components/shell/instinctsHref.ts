// 侧栏「本能」入口的深链（agent 方案 P12 本能管理入口）：
// - 个人空间：带当前智能体（当前会话的绑定身份，否则首页草稿的目标人），
//   本能页据此只展示本人的规则；
// - 团队空间 / 无当前人：不带 id，由本能页先请求选择（团队先选成员）。
export function instinctsHref(opts: {
  agentId: string | null | undefined;
  onTeam: boolean;
}): string {
  const id = opts.onTeam ? null : opts.agentId;
  return id ? `/instincts?agent_id=${encodeURIComponent(id)}` : "/instincts";
}
