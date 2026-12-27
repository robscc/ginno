"use client";

// 自 TeamShell.tsx 拆出的团队总览视图（设计稿视图 2）：纯渲染组件，
// props 与拆分前完全一致，TeamShell 仍以同样入参挂载。
import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Team } from "@/lib/types";
import { fmtTokens, type TeamUsage } from "./useTeamUsage";
import { fmtAway } from "./teamAway";

/** 团队总览（设计稿视图 2，方案 B 降本版）：状态卡网格——不挂多路 WS，
 *  只吃 team.changed 聚合快照 + 每卡 status_detail 摘要。状态语义与
 *  MemberPanel 同源（teams.status 权威），卡是「谁在干什么/谁卡住了/谁
 *  需要我」的一屏答案；要看全文点卡进成员工作台。 */
export function TeamOverview({
  team,
  filter,
  onFilter,
  onOpen,
  usage = null,
  usageLoading = false,
  usageFailed = false,
  onRefreshUsage,
}: {
  team: Team;
  filter: "all" | "active" | "needs";
  onFilter: (f: "all" | "active" | "needs") => void;
  onOpen: (instanceId: string, sessionId: string) => void;
  /** P2-5：团队成本聚合（TeamShell 低频拉取下发）。 */
  usage?: TeamUsage | null;
  usageLoading?: boolean;
  usageFailed?: boolean;
  onRefreshUsage?: () => void;
}) {
  const tc = useTranslations("chat");
  const rows = team.member_rows ?? [];
  // P2-16：总览卡的 elapsed 同样本地走字（快照值一到前端就冻结）。
  const [, setTick] = useState(0);
  useEffect(() => {
    const id = setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(id);
  }, []);
  const active = rows.filter((r) => r.status === "working" || r.status === "blocked" || r.status === "waiting" || r.status === "unknown");
  const needs = rows.filter((r) => r.status === "blocked" || r.status === "done");
  const shown = filter === "all" ? rows : filter === "active" ? active : needs;

  const STATUS_CHIP: Record<string, string> = {
    working: "border-blue-400/40 bg-blue-400/10 text-blue-400",
    blocked: "border-yellow-500/40 bg-yellow-500/10 text-yellow-500",
    waiting: "border-violet/40 bg-violet/10 text-violet",
    done: "border-green/40 bg-green/10 text-green",
    error: "border-red/40 bg-red/10 text-red",
    unknown: "border-line bg-card2/60 text-faint",
    idle: "border-line bg-card2/60 text-faint",
  };

  return (
    <div className="min-h-0 flex-1 overflow-y-auto px-6 py-4">
      {/* 过滤 chips（设计稿：全部/仅活跃/需要我，带计数） */}
      <div className="flex items-center gap-1.5">
        {([
          ["all", rows.length],
          ["active", active.length],
          ["needs", needs.length],
        ] as const).map(([k, n]) => (
          <button
            key={k}
            onClick={() => onFilter(k)}
            className={`rounded-full border px-2.5 py-1 text-xs transition-colors ${
              filter === k
                ? "border-violet/50 bg-violet/10 text-violet"
                : "border-line text-muted hover:text-txt"
            }`}
          >
            {tc(`team.ovFilter.${k}`)} ({n})
          </button>
        ))}
        <span className="ml-auto text-[11px] text-faint">
          {tc("team.ovHint")}
        </span>
      </div>

      {/* P2-5：团队合计成本（设计 §5.6 硬要求——多 agent 并行成本是单
          agent 数倍，必须让用户看得见）。口径 = 近 N 天全部成员会话。 */}
      {(usage || usageFailed) && (
        <div className="mt-2 flex items-center gap-2 rounded-lg border border-line bg-card px-3 py-1.5 text-[11px] text-muted">
          {usage ? (
            <>
              <span className="shrink-0 font-medium text-txt">
                {tc("team.usageTotalLabel", { days: usage.days })}
              </span>
              <span
                className="min-w-0 truncate tabular-nums"
                title={tc("team.usageTip", {
                  days: usage.days,
                  input: fmtTokens(usage.total.input_tokens),
                  output: fmtTokens(usage.total.output_tokens),
                  calls: usage.total.calls,
                })}
              >
                {usage.total.calls > 0
                  ? tc("team.usageTotalValue", {
                      tokens: fmtTokens(usage.total.total_tokens),
                      calls: usage.total.calls,
                    })
                  : tc("team.usageNone")}
              </span>
            </>
          ) : (
            <span className="min-w-0 flex-1 text-red/80">{tc("team.usageFailed")}</span>
          )}
          {usageFailed && usage && (
            <span className="shrink-0 text-red/80">{tc("team.usageFailed")}</span>
          )}
          {onRefreshUsage && (
            <button
              onClick={onRefreshUsage}
              disabled={usageLoading}
              className="ml-auto shrink-0 rounded p-0.5 text-faint transition-colors hover:text-muted disabled:opacity-60"
              title={tc("team.usageRefresh")}
            >
              <RefreshCw className={`h-3 w-3 ${usageLoading ? "animate-spin" : ""}`} />
            </button>
          )}
        </div>
      )}

      <div
        className="mt-3 grid gap-3"
        style={{ gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))" }}
      >
        {shown.map((r) => {
          const sids = r.session_ids?.length ? r.session_ids : [r.session_id].filter(Boolean);
          const chip = STATUS_CHIP[r.status] ?? STATUS_CHIP.idle;
          // P2-5：该实例累计 token（与成员面板同口径，tooltip 带明细）。
          const u = usage?.members.find((m) => m.instance_id === r.instance_id);
          return (
            <button
              key={r.instance_id}
              onClick={() => onOpen(r.instance_id, r.session_id)}
              className="flex flex-col rounded-xl border border-line bg-card p-3 text-left transition-colors hover:border-violet/40"
            >
              <div className="flex items-center gap-2">
                <span className="min-w-0 flex-1 truncate text-sm font-medium text-txt">
                  {r.instance_id === team.leader_instance_id ? "👑 " : ""}{r.display_name}
                </span>
                <span className={`shrink-0 rounded-full border px-1.5 py-px text-[10px] ${chip}`}>
                  {tc(`team.status.${r.status}`)}
                </span>
                <span className="shrink-0 text-[10px] tabular-nums text-faint">
                  {fmtAway(
                    r.last_active > 0
                      ? Math.max(0, Date.now() / 1000 - r.last_active)
                      : r.elapsed_s,
                  )}
                </span>
              </div>
              {/* 最近活动摘要（权威 status_detail，不前端二次判态）
                 注意：整张卡是 <button>，WebKit 里 button 内的文字不可选中，
                 data-selectable 在这里是无效声明，故不加；要可复制需把卡片
                 改成 div + 键盘语义，超出本次改造范围。 */}
              <div
                className={`mt-1.5 line-clamp-3 text-[11px] leading-relaxed ${
                  r.status === "blocked" ? "text-yellow-500/90" : "text-muted"
                }`}
                title={r.status_detail}
              >
                {r.status_detail || tc("team.noDetail")}
              </div>
              <div className="mt-auto flex items-center gap-2 pt-2 text-[10px] text-faint">
                <span className="truncate font-mono">{r.agent_id}</span>
                {r.model && <span className="truncate">· {r.model}</span>}
                <span>· {tc("team.ovSessions", { n: sids.length })}</span>
                {usage && (
                  <span
                    className="shrink-0 tabular-nums"
                    title={tc("team.usageTip", {
                      days: usage.days,
                      input: fmtTokens(u?.input_tokens ?? 0),
                      output: fmtTokens(u?.output_tokens ?? 0),
                      calls: u?.calls ?? 0,
                    })}
                  >
                    · {tc("team.usageTok", { n: fmtTokens(u?.total_tokens ?? 0) })}
                  </span>
                )}
                <span className="ml-auto shrink-0 text-violet">{tc("team.ovOpen")}</span>
              </div>
            </button>
          );
        })}
        {shown.length === 0 && (
          <div className="col-span-full py-10 text-center text-xs text-faint">
            {tc("team.ovEmpty")}
          </div>
        )}
      </div>

      {/* P2-19：教育性脚注——@ 的投递语义（原型 @ 菜单脚注的同款文案，
          @ 菜单本体 ComposerMenu 在本批次边界外，先落在总览/成员面板）。 */}
      <div className="mt-3 text-[10px] leading-relaxed text-faint">
        {tc("team.atDeliveryNote")}
      </div>
    </div>
  );
}
