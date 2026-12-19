"use client";

// TeamModeSelect - 团队「交流模式」与主持人（v1.3 P09）。
//
//   旧群（默认）  用户未点名 → 负责人；无负责人 → 广播。成员不互相点名（升级前行为）
//   点名          未点名 = 仅公告（零调用）；成员只响应显式结构化点名
//   主持          未点名 → 交给主持人；主持人缺席提示改选，不静默换人
//   自由          未点名 → 主持人（若有）否则全体；受预算约束、不自触发
//
// 主持人是成员实例（允许没有负责人）。切换即 PATCH /api/teams/{id}，服务端校验；
// 非法值 422 以 notice 回显。判定在 teamTopicHelpers（moderatorOf / moderatorMissing）。

import { useId } from "react";
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";
import { moderatorMissing, moderatorOf } from "./teamTopicHelpers";

const selCls =
  "h-9 rounded-md border border-line bg-card px-2 text-xs text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet";

export type ModeChoice = "" | "mention" | "moderator" | "free";

export function TeamModeSelect({
  team,
  onChange,
}: {
  team: Team;
  onChange: (patch: { mode?: ModeChoice; moderator_instance_id?: string }) => Promise<void>;
}) {
  const tc = useTranslations("chat");
  const id = useId();
  const mode = (team.mode ?? "") as ModeChoice;
  const moderator = moderatorOf(team);
  const missing = moderatorMissing(team);
  const explicit = team.moderator_instance_id ? team.member_rows?.find((r) => r.instance_id === team.moderator_instance_id) : undefined;
  return (
    <div className="flex flex-wrap items-center gap-2 px-4 py-1.5 text-[11px] text-faint" data-testid="team-mode">
      <label htmlFor={`${id}-mode`} className="shrink-0">
        {tc("team.mode.label")}
      </label>
      <select
        id={`${id}-mode`}
        value={mode}
        onChange={(e) => void onChange({ mode: e.target.value as ModeChoice })}
        className={selCls}
        aria-describedby={`${id}-hint`}
      >
        <option value="">{tc("team.mode.legacy")}</option>
        <option value="mention">{tc("team.mode.mention")}</option>
        <option value="moderator">{tc("team.mode.moderator")}</option>
        <option value="free">{tc("team.mode.free")}</option>
      </select>
      <span id={`${id}-hint`} className="min-w-0 max-w-[520px] truncate" title={tc(`team.mode.hint.${mode || "legacy"}`)}>
        {tc(`team.mode.hint.${mode || "legacy"}`)}
      </span>
      {mode !== "" && (
        <>
          <label htmlFor={`${id}-mod`} className="ml-2 shrink-0">
            {tc("team.mode.moderator")}
          </label>
          <select
            id={`${id}-mod`}
            value={explicit?.instance_id ?? ""}
            onChange={(e) => void onChange({ moderator_instance_id: e.target.value })}
            className={selCls}
          >
            <option value="">{tc("team.mode.moderatorDefault")}</option>
            {(team.member_rows ?? []).map((r) => (
              <option key={r.instance_id} value={r.instance_id}>
                {r.label ?? r.display_name}
              </option>
            ))}
          </select>
          {missing && (
            <span className="rounded-full border border-yellow-500/40 bg-yellow-500/10 px-2 py-0.5 text-yellow-500">
              {tc("team.mode.moderatorMissing")}
            </span>
          )}
          {!missing && moderator && !explicit && (
            <span className="truncate">{tc("team.mode.moderatorNow", { name: moderator.label ?? moderator.display_name })}</span>
          )}
        </>
      )}
    </div>
  );
}
