// 团队空间的「多久之前」时间格式化：自 TeamShell.tsx 原样搬出，
// 供 TeamShell（未读汇总横幅）与 TeamOverview（总览卡）共用。
export function fmtAway(s: number): string {
  if (!s || s < 0) return "—";
  if (s < 60) return `${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${Math.round(s % 60)}s`;
  return `${Math.floor(m / 60)}h${m % 60}m`;
}
