"use client";

import { useTranslations } from "next-intl";
import { UserRound } from "lucide-react";
import type { AgentConfig } from "@/lib/types";
import { AgentIcon } from "@/components/icons";
import type { TeamMemberGroup } from "@/components/shell/instinctsHref";

/** 本能管理对象选择器（P12）：`/instincts` 缺身份时先选人——不猜默认人、不展示全库。
 *  选人只回调宿主（宿主换 URL 查询参数，零会话 PATCH）。
 *
 *  `teams` 给定时是团队入口（P12-04「团队内点击先选成员」）：只列团队成员并按群
 *  分组；没有任何成员 → 提示先添加成员（不回退到全部角色）。 */
export function AgentPicker({
  agents,
  loading,
  onPick,
  teams,
}: {
  agents: AgentConfig[];
  loading: boolean;
  onPick: (id: string) => void;
  teams?: TeamMemberGroup[];
}) {
  const t = useTranslations("instincts");
  const teamMode = teams !== undefined;
  type Row = { id: string; name: string; icon?: string };
  const sections: Array<{ key: string; heading: string; rows: Row[] }> = teamMode
    ? (teams ?? []).map((g) => ({
        key: g.team_id,
        heading: g.team_name,
        rows: g.members.map((m) => ({ id: m.agent_id, name: m.display_name })),
      }))
    : [{ key: "", heading: "", rows: agents.map((a) => ({ id: a.id, name: a.name, icon: a.icon })) }];
  const total = sections.reduce((n, s) => n + s.rows.length, 0);
  const Empty = (
    <div
      className="rounded-lg border border-dashed border-line2 px-4 py-8 text-center text-xs text-faint"
      data-testid={teamMode ? "instincts-team-empty" : "instincts-agent-empty"}
    >
      {t(teamMode ? "pick.teamEmpty" : "pick.empty")}
    </div>
  );
  return (
    <div
      className="mx-auto max-w-3xl px-4 py-6"
      data-testid={teamMode ? "instincts-team-picker" : "instincts-agent-picker"}
      role="region"
      aria-label={t(teamMode ? "pick.teamTitle" : "pick.title")}
    >
      <h2 className="mb-4 flex items-center gap-2 text-[1rem] font-semibold">
        <UserRound className="h-4 w-4 text-violet" aria-hidden />
        {t(teamMode ? "pick.teamTitle" : "pick.title")}
      </h2>
      <p className="mb-4 text-xs leading-relaxed text-faint">
        {t(teamMode ? "pick.teamDescription" : "pick.description")}
      </p>
      {total === 0 ? (
        loading && !teamMode ? null : Empty
      ) : (
        sections.map((s) => (
          <div key={s.key} className="mb-3" data-testid={teamMode ? "instincts-team-group" : undefined}>
            {s.heading && (
              <div className="mb-1.5 text-[11px] font-semibold text-muted">
                {t("pick.teamGroup", { name: s.heading })}
              </div>
            )}
            <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {s.rows.map((a) => (
                <li key={a.id}>
                  <button
                    type="button"
                    onClick={() => onPick(a.id)}
                    data-testid={`instincts-pick-${a.id}`}
                    data-agent-id={a.id}
                    className="flex min-h-11 w-full items-center gap-3 rounded-lg border border-line bg-card px-3 py-2.5 text-left transition-colors hover:border-violet/50 hover:bg-card2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
                  >
                    <AgentIcon name={a.icon} className="h-4 w-4 shrink-0 text-muted" aria-hidden />
                    <span className="min-w-0">
                      <span className="block truncate text-[13px] text-txt">{a.name}</span>
                      <span className="block truncate font-mono text-[11px] text-faint">{a.id}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        ))
      )}
    </div>
  );
}
