"use client";

// 自 TeamShell.tsx 拆出的未读汇总横幅（设计稿视图 1 顶部）：done 未读 + blocked
// 需要你，一屏收拢「谁在等我」。收起状态与 away 口径仍由 TeamShell 计算后传入。
import { useTranslations } from "next-intl";
import type { Team, TeamMemberRow } from "@/lib/types";
import { fmtAway } from "./teamAway";

export interface TeamDigestBannerProps {
  team: Team;
  /** 该团队的横幅是否已收起（digestCollapsed[team.id]）。 */
  collapsed: boolean;
  /** 上次查看本团队的时间（秒）；null = 无记录。 */
  awaySince: number | null;
  onExpand: () => void;
  onCollapse: () => void;
  onOpenMember: (row: TeamMemberRow) => void;
}

export function TeamDigestBanner({
  team,
  collapsed,
  awaySince,
  onExpand,
  onCollapse,
  onOpenMember,
}: TeamDigestBannerProps) {
  const tc = useTranslations("chat");


  const rows = team.member_rows ?? [];
  const notables = rows.filter(
    (r) => r.status === "done" || r.status === "blocked",
  );
  if (notables.length === 0) return null;
  if (collapsed) {
    return (
      <div className="mx-4 mt-2 flex items-center gap-2 rounded-lg border border-line bg-card px-3 py-1.5 text-xs">
        <span>⏱</span>
        <span className="min-w-0 flex-1 truncate text-muted">
          {tc("team.digestCollapsedLine", { n: notables.length })}
        </span>
        <button
          onClick={() => onExpand()}
          className="shrink-0 text-[11px] text-violet hover:underline"
        >
          {tc("team.digestExpand")}
        </button>
      </div>
    );
  }
  const awayMin = awaySince
    ? Math.max(1, Math.round((Date.now() / 1000 - awaySince) / 60))
    : null;
  return (
    <div className="mx-4 mt-2 rounded-lg border border-line bg-card px-3 py-2 text-xs">
      <div className="flex items-center gap-2">
        <span>⏱</span>
        <span className="flex-1 font-medium text-txt">
          {awayMin === null
            ? tc("team.digestTitleNoAway")
            : tc("team.digestTitle", { min: awayMin })}
        </span>
        <button
          onClick={() => onCollapse()}
          className="text-[11px] text-faint hover:text-muted"
        >
          {tc("team.digestCollapse")}
        </button>
      </div>
      <div className="mt-1.5 flex flex-col gap-1">
        {notables.map((r) => (
          <button
            key={r.instance_id}
            onClick={() => onOpenMember(r)}
            className="flex items-center gap-2 rounded px-1 py-0.5 text-left transition-colors hover:bg-card2"
          >
            <span className="w-16 shrink-0 truncate text-muted">
              {r.display_name}
            </span>
            <span
              className={
                r.status === "blocked"
                  ? "shrink-0 text-yellow-500"
                  : "shrink-0 text-green-500"
              }
            >
              {r.status === "blocked"
                ? tc("team.digestBlocked", {
                    time: fmtAway(
                      r.last_active > 0
                        ? Math.max(0, Date.now() / 1000 - r.last_active)
                        : r.elapsed_s,
                    ),
                  })
                : tc("team.digestUnread")}
            </span>
            <span className="min-w-0 flex-1 truncate text-faint" title={r.status_detail}>
              {r.status_detail}
            </span>
          </button>
        ))}
      </div>
    </div>
  );

}
