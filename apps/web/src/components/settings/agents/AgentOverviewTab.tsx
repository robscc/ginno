"use client";

// AgentOverviewTab — 「概览」页签（P04-01）：职责、技能 / 记忆 / 会话入口、最近活动、
// 已加入团队、子智能体覆盖数、最近工作与智能体首页入口。只读、不发写请求。

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import { relTime } from "@/lib/utils";
import type { AgentConfig, Team } from "@/lib/types";
import { countOverrides } from "@/lib/agents/agentDirectory";
import { recentSessionsOf } from "./AgentHome";

export type DetailTab = "overview" | "identity" | "tools" | "skills" | "memory" | "instincts" | "subagents";

export function AgentOverviewTab({
  agent,
  onTab,
  onOpenHome,
  onOpenSession,
}: {
  agent: AgentConfig;
  onTab: (t: DetailTab) => void;
  onOpenHome: () => void;
  onOpenSession: (id: string) => void;
}) {
  const t = useTranslations("settings.agents.dir.overview");
  const tt = useTranslations("settings.agents.dir.tabs");
  const g = useGinno();
  const [teams, setTeams] = useState<Team[] | null>(null);
  const mine = recentSessionsOf(g.sessions, agent.id, 50);
  const last = mine[0]?.updated ?? null;
  const total = g.sessions.filter((s) => s.agent_id === agent.id && !s.parent_session_id).length;

  useEffect(() => {
    let alive = true;
    api
      .listTeams()
      .then((r) => {
        if (!alive) return;
        // 所属团队由反向索引得到（配置里没有成员清单）：成员 agent_id 命中即算。
        setTeams((r.teams || []).filter((tm) => (tm.members || []).some((m) => m.agent_id === agent.id)));
      })
      .catch(() => {
        if (alive) setTeams([]);
      });
    return () => {
      alive = false;
    };
  }, [agent.id]);

  const entry = (tab: DetailTab, label: string, value: string) => (
    <button
      type="button"
      onClick={() => onTab(tab)}
      className="flex min-h-11 w-full items-center justify-between gap-3 rounded-lg border border-line px-3 py-2 text-left hover:border-violet/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
    >
      <span className="text-sm text-txt">{label}</span>
      <span className="text-xs text-faint">{value} →</span>
    </button>
  );

  return (
    <div className="flex flex-col gap-4" data-agent-overview={agent.id}>
      <section>
        <h3 className="text-sm font-medium text-txt">{t("duties")}</h3>
        <p className="mt-1 whitespace-pre-wrap text-sm text-muted">{agent.description || t("noDuties")}</p>
      </section>

      <ul className="grid gap-2 grid-cols-[repeat(auto-fit,minmax(min(100%,205px),1fr))]" aria-label={t("skills")}>
        <li>{entry("identity", tt("identity"), agent.model || agent.provider || "")}</li>
        <li>{entry("instincts", tt("instincts"), "")}</li>
        <li>{entry("skills", t("skills"), "")}</li>
        <li>{entry("memory", t("memory"), "")}</li>
        <li>{entry("subagents", t("overrides"), String(countOverrides(agent)))}</li>
        <li>{entry("tools", tt("tools"), !agent.tools_allow.length || agent.tools_allow.includes("*") ? "*" : String(agent.tools_allow.length))}</li>
      </ul>

      <section className="grid gap-3 sm:grid-cols-3">
        <div className="rounded-lg border border-line px-3 py-2">
          <div className="text-[11px] text-faint">{t("sessions")}</div>
          <div className="text-lg text-txt">{total}</div>
        </div>
        <div className="rounded-lg border border-line px-3 py-2">
          <div className="text-[11px] text-faint">{t("recentActivity")}</div>
          <div className="text-sm text-txt">{last ? relTime(last) : "—"}</div>
        </div>
        <div className="min-w-0 rounded-lg border border-line px-3 py-2">
          <div className="text-[11px] text-faint">{t("teams")}</div>
          <div className="truncate text-sm text-txt" title={(teams || []).map((x) => x.name).join("、")}>
            {teams === null ? "…" : teams.length ? teams.map((x) => x.name).join("、") : t("noTeams")}
          </div>
        </div>
      </section>

      <section>
        <h3 className="text-sm font-medium text-txt">{t("recentWork")}</h3>
        {mine.length === 0 ? (
          <p className="mt-1 text-sm text-faint">{t("noRecent")}</p>
        ) : (
          <ul className="mt-1 divide-y divide-line rounded-lg border border-line">
            {mine.slice(0, 5).map((s) => (
              <li key={s.id}>
                <button
                  type="button"
                  onClick={() => onOpenSession(s.id)}
                  className="flex min-h-11 w-full items-center gap-3 px-3 py-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
                >
                  <span className="min-w-0 flex-1 truncate text-sm text-txt">{s.title || s.id}</span>
                  <span className="shrink-0 text-xs text-faint">{relTime(s.updated)}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <div>
        <button
          type="button"
          onClick={onOpenHome}
          className="min-h-11 rounded-lg border border-violet/40 px-4 text-sm text-violet hover:bg-violet/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
        >
          {t("openHome")}
        </button>
      </div>
    </div>
  );
}
