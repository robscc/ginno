"use client";

// 执行记录面板（scheduled-tasks-design.md §3.5）：时间升/降序切换 + 任务/
// 目标/状态过滤 + 日期范围（近 1/7/30 天，客户端过滤）+ 50 行/页分页。
// 行点击按目标分流进回放（prompt → 影子会话回放；workflow → run 视图），
// missed/skipped 行不可点。

import { useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import { ArrowDown, ArrowUp, Loader2, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import { useTip } from "@/components/settings/usage/charts";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import { clickedWhileSelecting } from "@/lib/utils";
import type { ScheduleConfig, ScheduleRun } from "@/lib/types";
import {
  fmtClock,
  fmtDayPrefix,
  fmtDuration,
  runReplayable,
  statusMeta,
} from "./shared";

const PAGE_SIZE = 50;
// 范围过滤在客户端做（API 的 date 是单日），最多向后取 6 页兜底。
const MAX_PAGES = 6;

/** 影子会话被删（DATA-06）：记录保留（含摘要），回放目标已不存在。
 *  注意只认显式 `session_missing`——失败在创建会话之前的运行 session_id
 *  本来就是空的，不能当作「已删除」而常驻一个禁用的「打开」入口。 */
function sessionDeleted(r: ScheduleRun): boolean {
  return r.target_type === "prompt" && r.session_missing === true;
}

export function RunsPanel({
  cfg,
  refreshKey,
  dateFilter,
  onClearDateFilter,
  taskFilter,
  onClearTaskFilter,
  onSeenChange,
}: {
  cfg: ScheduleConfig;
  refreshKey: number;
  /** 时间条点进来的单日过滤（YYYY-MM-DD）；null = 用范围选择。 */
  dateFilter: string | null;
  onClearDateFilter: () => void;
  /** 任务过滤（复核缺口④）：run-now 回执丢失的「查看此任务运行记录」带
   *  跳入——非空时列表锁定在该任务，chip 可清除恢复全部。 */
  taskFilter: { id: string; name: string } | null;
  onClearTaskFilter: () => void;
  /** 已读状态变化（单条/全部）：父级重拉 cfg（页签角标）+ bump 本面板。 */
  onSeenChange: () => void;
}) {
  const g = useGinno();
  const tr = useTranslations("sched");
  // 删除执行记录（不可撤销）：待确认的那一行 + 最近一次失败反馈。
  const [confirmRun, setConfirmRun] = useState<ScheduleRun | null>(null);
  const [deleteError, setDeleteError] = useState(false);
  // 执行失败的详情 tooltip（2026-10-28）：摘要列被 truncate，错误原因/原始
  // 错误/error_kind 都要能悬停看全。宽 520 而不是通用 320——模型报错常带
  // provider/URL 长串，窄 tooltip 折行太碎。
  const { show, hide, move, tipEl } = useTip({ maxWidth: 520 });

  /** 该行有没有可展开的错误详情（决定 tooltip 与原生 title 是否二选一）。 */
  const hasErrorDetail = (r: ScheduleRun): boolean =>
    !!(r.error || r.error_hint || (r.status === "error" && r.summary));

  /** 错误详情 tooltip 内容：人话原因 → 原始错误 → 运行 id + 回放可用性。 */
  const errorTipNode = (r: ScheduleRun) => {
    const replayable = runReplayable(r);
    const deleted = r.target_type === "prompt" && r.session_missing === true;
    return (
      <div className="space-y-1.5">
        <div className="flex items-center gap-1.5 font-medium">
          <span className="shrink-0 text-red">✕ {statusMeta(r.status).label}</span>
          <span className="min-w-0 truncate text-txt">{r.task_name}</span>
          <span className="ml-auto shrink-0 text-[10.5px] text-faint tabular-nums">
            {fmtDayPrefix(r.scheduled_at ?? r.started_at)} {fmtClock(r.started_at ?? r.scheduled_at)}
          </span>
        </div>
        {r.error_hint && (
          <div className="flex gap-2">
            <span className="shrink-0 text-faint">{tr("runs.errorHint")}</span>
            <span className="whitespace-pre-wrap break-words text-yellow/90">{r.error_hint}</span>
          </div>
        )}
        {r.error && (
          <div>
            <div className="text-faint">{tr("runs.errorDetail")}</div>
            <div className="mt-0.5 max-h-52 overflow-hidden whitespace-pre-wrap break-words rounded border border-line/60 bg-base/60 px-2 py-1 font-mono text-[11px] text-red/90">
              {r.error}
            </div>
          </div>
        )}
        {!r.error && r.summary && (
          <div>
            <div className="text-faint">{tr("runs.colSummary")}</div>
            <div className="mt-0.5 max-h-52 overflow-hidden whitespace-pre-wrap break-words text-muted">
              {r.summary}
            </div>
          </div>
        )}
        <div className="flex items-center gap-1.5 border-t border-line/60 pt-1.5 text-[10.5px] text-faint">
          <span className="font-mono">{r.run_id}</span>
          <span>·</span>
          <span>{r.trigger === "manual" ? tr("trigger.manual") : tr("trigger.scheduled")}</span>
          <span className="ml-auto text-violet">
            {replayable ? tr("runs.rowClick") : deleted ? tr("runs.sessionDeleted") : tr("runs.noReplay")}
          </span>
        </div>
      </div>
    );
  };
  // 范围选项（catalog 驱动；原模块级英文常量迁入 sched.runs.range*）。
  const rangeOptions: Array<[string, string]> = [
    ["1", tr("runs.range1d")],
    ["7", tr("runs.range7d")],
    ["30", tr("runs.range30d")],
  ];
  // workflow 目标的回放是工作区路由里的 RunSubSessionView——从本页点开要推回 "/"。
  const router = useRouter();
  const [rows, setRows] = useState<ScheduleRun[]>([]);
  const [loading, setLoading] = useState(true);
  const [sort, setSort] = useState<"desc" | "asc">("desc");
  const [taskId, setTaskId] = useState("");
  // 任务过滤（复核缺口④）：父级（run-now 对账跳转）注入时锁定 taskId；
  // 清除 chip 恢复自由过滤。内部 select 改动仍以用户输入为准。
  useEffect(() => {
    setTaskId(taskFilter?.id ?? "");
  }, [taskFilter?.id]);
  const [targetType, setTargetType] = useState("");
  const [status, setStatus] = useState("");
  const [seen, setSeen] = useState<"" | "unseen" | "seen">("");
  const [range, setRange] = useState("7");
  const [page, setPage] = useState(0);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    (async () => {
      const acc: ScheduleRun[] = [];
      for (let p = 1; p <= MAX_PAGES; p++) {
        try {
          const r = await api.listScheduleRuns({
            task_id: taskId || undefined,
            target_type: targetType || undefined,
            status: status || undefined,
            seen: seen || undefined,
            date: dateFilter ?? undefined,
            sort,
            page: p,
          });
          acc.push(...(r.rows ?? []));
          // 拿满一页才继续；总数/短页都说明到底了。
          if ((r.rows?.length ?? 0) < PAGE_SIZE) break;
        } catch {
          break;
        }
      }
      if (alive) {
        setRows(acc);
        setLoading(false);
        setPage(0);
      }
    })();
    return () => {
      alive = false;
    };
  }, [taskId, targetType, status, seen, sort, dateFilter, refreshKey]);

  // 日期范围（近 N 天）客户端过滤；dateFilter 模式下服务端已按单日过滤。
  const filtered = useMemo(() => {
    if (dateFilter) return rows;
    const cutoff = Date.now() / 1000 - Number(range) * 86400;
    return rows.filter((r) => (r.scheduled_at ?? r.started_at ?? 0) >= cutoff);
  }, [rows, range, dateFilter]);

  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const pageRows = filtered.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);

  // schedule-unseen：点开一条结果 = 已读。可点行进回放；missed/skipped 没有
  // 回放可进，点击仅消红点（否则错过记录永远无法标已读）。已读先本地乐观
  // 置位（行红点立即消失），父级 onSeenChange 刷新页签角标，侧栏红点由
  // runs_seen WS 事件即时消除。
  const markOne = (r: ScheduleRun) => {
    if (r.seen !== false) return;
    setRows((prev) => prev.map((x) => (x.run_id === r.run_id ? { ...x, seen: true } : x)));
    void api.markScheduleRunsSeen({ run_id: r.run_id }).then(() => onSeenChange());
  };

  const markAll = () => {
    setRows((prev) => prev.map((x) => ({ ...x, seen: true })));
    void api.markScheduleRunsSeen({ all: true }).then(() => onSeenChange());
  };

  /** 运行中（含正在补跑）的记录不能删：终态行在执行结束后才追加，删了也会回来。 */
  const runDeletable = (r: ScheduleRun) => r.status !== "running" && r.status !== "caught_up";

  // 成功：本地移除该行、页码回落、父级刷新角标；失败：行保留 + 表格上方红色反馈。
  // 不自动重发删除请求（删除不是幂等的重试对象）。失败反馈只用中性文案——断连时
  // 浏览器抛的是 "Failed to fetch" 之类技术串，不展示。
  const doDelete = async (r: ScheduleRun) => {
    setConfirmRun(null);
    try {
      await api.deleteScheduleRun(r.run_id);
      setDeleteError(false);
      setRows((prev) => prev.filter((x) => x.run_id !== r.run_id));
      setPage((p) => (filtered.filter((x) => x.run_id !== r.run_id).length <= p * PAGE_SIZE ? Math.max(0, p - 1) : p));
    } catch {
      setDeleteError(true);
    } finally {
      onSeenChange();
    }
  };

  const openRun = (r: ScheduleRun) => {
    if (!runReplayable(r)) {
      markOne(r); // 被删会话 / 失败在创建会话前 / missed / skipped：只消红点
      return;
    }
    markOne(r);
    if (r.target_type === "workflow" && r.workflow_run_id) {
      g.openRunView(r.workflow_run_id);
      router.push("/");
    } else if (r.target_type === "prompt") {
      // 影子会话回放（ScheduleRunView）在 main 顶层挂载，不离开当前路由。
      g.openScheduleRun(r);
    }
  };

  // P0-1：状态 chip 的颜色分级——红色=需要用户动手（运行时陈旧/密钥/网络），
  // 黄色=供应商侧或正在补跑（内容审核、限流、caught_up），不误报「你搞坏了」。
  const chipMeta = (r: ScheduleRun) => {
    if (r.status === "caught_up") {
      return { label: tr("status.caughtUp"), color: "var(--st-missed)", glyph: "◷", hollow: false };
    }
    const meta = statusMeta(r.status);
    if (r.status === "error" && (r.error_kind === "content_policy" || r.error_kind === "rate_limit")) {
      return { ...meta, color: "var(--st-missed)" };
    }
    return meta;
  };

  return (
    <div>
      {/* 过滤行（§3.5）：排序 / 任务 / 目标 / 状态 / 日期 */}
      <div className="mb-3 flex flex-wrap items-center gap-2 text-xs text-muted">
        <button
          onClick={() => setSort((s) => (s === "desc" ? "asc" : "desc"))}
          className="flex items-center gap-1 rounded-lg border border-line px-2 py-1 hover:text-txt"
          title={tr("runs.sortTitle")}
        >
          {tr("runs.time")} {sort === "desc" ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />}
        </button>
        <select className="field w-auto px-2 py-1 text-xs" value={taskId} onChange={(e) => setTaskId(e.target.value)}>
          <option value="">{tr("runs.taskAll")}</option>
          {cfg.tasks.map((t) => (
            <option key={t.id} value={t.id}>
              {t.name}
            </option>
          ))}
        </select>
        <select
          className="field w-auto px-2 py-1 text-xs"
          value={targetType}
          onChange={(e) => setTargetType(e.target.value)}
        >
          <option value="">{tr("runs.targetAll")}</option>
          <option value="prompt">{tr("runs.targetPrompt")}</option>
          <option value="workflow">{tr("runs.targetWorkflow")}</option>
        </select>
        <select className="field w-auto px-2 py-1 text-xs" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">{tr("runs.statusAll")}</option>
          <option value="ok">{tr("status.ok")}</option>
          <option value="error">{tr("status.error")}</option>
          <option value="running">{tr("status.running")}</option>
          <option value="missed">{tr("status.missed")}</option>
          <option value="skipped_overlap">{tr("status.skipped")}</option>
        </select>
        {/* 已读过滤（schedule-unseen）——与状态过滤正交，可组合 */}
        <select
          className="field w-auto px-2 py-1 text-xs"
          value={seen}
          onChange={(e) => setSeen(e.target.value as "" | "unseen" | "seen")}
        >
          <option value="">{tr("runs.seenAll")}</option>
          <option value="unseen">{tr("runs.seenUnseen")}</option>
          <option value="seen">{tr("runs.seenSeen")}</option>
        </select>
        {(cfg.unseen?.total ?? 0) > 0 && (
          <button
            onClick={markAll}
            title={tr("runs.markAllSeenTitle")}
            className={`flex items-center gap-1 rounded-lg border px-2 py-1 transition-colors ${
              (cfg.unseen?.error ?? 0) + (cfg.unseen?.missed ?? 0) > 0
                ? "border-red/40 text-red hover:bg-red/10"
                : "border-violet/40 text-violet hover:bg-violet/10"
            }`}
          >
            ● {tr("runs.markAllSeen", { n: cfg.unseen?.total ?? 0 })}
          </button>
        )}
        {dateFilter ? (
          <span className="flex items-center gap-1.5 rounded-lg border border-violet/50 bg-violet/10 px-2 py-1 text-violet">
            {dateFilter}
            <button onClick={onClearDateFilter} title={tr("runs.clearDate")} className="text-violet/70 hover:text-violet">
              ✕
            </button>
          </span>
        ) : (
          <select className="field w-auto px-2 py-1 text-xs" value={range} onChange={(e) => setRange(e.target.value)}>
            {rangeOptions.map(([v, label]) => (
              <option key={v} value={v}>
                {label}
              </option>
            ))}
          </select>
        )}
        {taskFilter ? (
          <span
            data-testid="runs-task-filter-chip"
            className="flex items-center gap-1.5 rounded-lg border border-violet/50 bg-violet/10 px-2 py-1 text-violet"
            title={taskFilter.id}
          >
            <span className="max-w-[10rem] truncate">{taskFilter.name}</span>
            <button onClick={onClearTaskFilter} title={tr("runs.clearTask")} className="text-violet/70 hover:text-violet">
              ✕
            </button>
          </span>
        ) : null}
        <span className="ml-auto whitespace-nowrap text-[11px] text-faint">{tr("runs.count", { n: filtered.length })}</span>
      </div>

      {deleteError && (
        <div
          role="alert"
          data-testid="runs-delete-failed"
          className="mb-2 rounded-lg border border-red/40 bg-red/10 px-3 py-1.5 text-xs text-red"
        >
          {tr("runs.deleteFailed")}
        </div>
      )}
      {loading ? (
        <div className="flex items-center gap-2 py-10 text-sm text-faint">
          <Loader2 className="h-4 w-4 animate-spin" /> {tr("runs.loading")}
        </div>
      ) : pageRows.length === 0 ? (
        <div className="rounded-xl border border-dashed border-line py-10 text-center text-sm text-faint">
          {tr("runs.empty")}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-line">
          {/* table-fixed：列宽由表头定死、表总宽恒等于容器宽——摘要列吃剩余
              宽度并 truncate，任何窗口宽度下都不再出现横向滚动条（GINNO-6）。
              之前 auto 布局下各列宽度上限之和 ≈ 820px（时间~108 + 任务160 +
              目标48 + 触发48 + 状态~110 + 耗时~64 + 摘要304），远超页面列的
              可用宽 720px（max-w-3xl 768 − px-6×2），min-w-[700px] 的下限根本
              不起约束作用，默认宽度下也稳定溢出 ~100px 出滚动条。窄容器时
              各固定列宽不变、摘要先被压缩，极端窄才可能溢出（wrapper 兜底
              横向滚动）。「打开」hover 入口在摘要列内 shrink-0，不受挤压。 */}
          <table className="w-full table-fixed text-left text-xs">
            <thead>
              <tr className="whitespace-nowrap border-b border-line text-[11px] text-faint">
                <th className="w-[108px] px-3 py-2 font-medium">{tr("runs.colTime")}</th>
                <th className="w-[112px] px-3 py-2 font-medium">{tr("runs.colTask")}</th>
                <th className="w-10 px-3 py-2 font-medium">{tr("runs.colTarget")}</th>
                <th className="w-[88px] px-3 py-2 font-medium">{tr("runs.colTrigger")}</th>
                <th className="w-[128px] px-3 py-2 font-medium">{tr("runs.colStatus")}</th>
                <th className="w-16 px-3 py-2 font-medium">{tr("runs.colDuration")}</th>
                <th className="px-3 py-2 font-medium">{tr("runs.colSummary")}</th>
              </tr>
            </thead>
            <tbody>
              {pageRows.map((r) => {
                const meta = chipMeta(r);
                const deleted = sessionDeleted(r);
                const replayable = runReplayable(r);
                // 不可回放且不是「会话被删」：失败在创建会话之前 / missed /
                // skipped——不存在可打开的目标，也不该留任何「打开」入口。
                const noReplay = !replayable && !deleted;
                // 有错误详情的行：摘要列 hover 出富 tooltip；原生 title 让位，
                // 免得系统 tooltip 和自定义 tooltip 同时冒出来。
                const detail = hasErrorDetail(r);
                const dur =
                  r.started_at && r.finished_at ? fmtDuration(r.finished_at - r.started_at) : r.started_at ? "…" : "—";
                return (
                  <tr
                    key={r.run_id}
                    data-selectable
                    onClick={(e) => {
                      // 拖选正文不算点击：mouseup 后浏览器仍会派发 click，
                      // 若选区落在本行内，说明用户是在选摘要，不要顺手打开回放。
                      if (clickedWhileSelecting(e)) return;
                      openRun(r);
                    }}
                    className={`group border-b border-line/60 last:border-0 ${
                      replayable ? "cursor-pointer transition-colors hover:bg-card2/60" : ""
                    }`}
                    title={
                      detail
                        ? undefined
                        : replayable
                          ? tr("runs.rowClick")
                          : deleted
                            ? tr("runs.sessionDeleted")
                            : r.status === "missed"
                            ? tr("runs.rowMissed")
                            : noReplay
                              ? tr("runs.noReplay")
                              : undefined
                    }
                  >
                    <td className="overflow-hidden whitespace-nowrap px-3 py-2 text-muted tabular-nums">
                      {/* 未读点（schedule-unseen）：颜色跟状态走——红=错误、
                          黄=错过、紫=成功/跳过；点开该行即消除 */}
                      {r.seen === false && (
                        <span
                          className={`mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle ${
                            r.status === "error" ? "bg-red" : r.status === "missed" ? "bg-yellow" : "bg-violet"
                          }`}
                        />
                      )}
                      {fmtDayPrefix(r.scheduled_at ?? r.started_at)} {fmtClock(r.started_at ?? r.scheduled_at)}
                    </td>
                    <td className="overflow-hidden px-3 py-2 text-txt" title={r.task_name}>
                      <div className="truncate">{r.task_name}</div>
                    </td>
                    <td className="px-3 py-2">{r.target_type === "workflow" ? "⚡" : "💬"}</td>
                    <td className="overflow-hidden whitespace-nowrap px-3 py-2 text-faint">
                      {r.trigger === "manual" ? (
                        tr("trigger.manual")
                      ) : r.trigger === "catch_up" ? (
                        // 补跑是「定时」点的补救：保留原触发语义 + 后缀标注。
                        <span title={tr("trigger.catchUp")}>
                          {tr("trigger.scheduled")}
                          <span className="text-yellow"> · {tr("trigger.catchUp")}</span>
                        </span>
                      ) : (
                        tr("trigger.scheduled")
                      )}
                    </td>
                    <td className="overflow-hidden whitespace-nowrap px-3 py-2">
                      <span
                        className="inline-flex items-center gap-1 rounded-full border px-1.5 py-px"
                        style={{
                          borderColor: meta.hollow ? undefined : meta.color,
                          color: meta.color,
                          ...(meta.hollow ? { borderStyle: "dashed" as const } : {}),
                        }}
                        title={
                          r.status === "missed"
                            ? tr("runs.rowMissed")
                            : detail
                              ? undefined
                              : r.error_hint || r.error || undefined
                        }
                      >
                        {meta.glyph} {meta.label}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-faint tabular-nums">{dur}</td>
                    <td
                      className="overflow-hidden px-3 py-2 text-muted"
                      onMouseEnter={detail ? (e) => show(errorTipNode(r), e) : undefined}
                      onMouseMove={detail ? move : undefined}
                      onMouseLeave={detail ? hide : undefined}
                    >
                      <div className="flex items-center gap-1.5">
                        <div className="min-w-0 flex-1">
                          <div className="truncate" title={detail ? undefined : (r.summary ?? undefined)}>
                            {r.summary ?? (r.error ? <span className="text-red">{r.error}</span> : "—")}
                          </div>
                          {/* P0-1：error_hint 是人话原因（后端按 locale 出文案），
                              缩一级放在错误摘要下方，原始 error 仍留在 chip 的 title。 */}
                          {r.error_hint && (
                            <div className="truncate text-[10px] text-faint" title={detail ? undefined : r.error_hint}>
                              {r.error_hint}
                            </div>
                          )}
                        </div>
                        {/* 显式回放入口：hover 才出现，让「整行可点」可被发现 */}
                        {replayable && (
                          <span className="shrink-0 rounded-md border border-violet/40 px-1.5 py-px text-[10px] text-violet opacity-0 transition-opacity group-hover:opacity-100">
                            {tr("runs.open")}
                          </span>
                        )}
                        {/* 删除入口：hover 才出现；运行中的行禁用并说明原因。 */}
                        <button
                          type="button"
                          disabled={!runDeletable(r)}
                          title={runDeletable(r) ? tr("runs.deleteTitle") : tr("runs.deleteRunningTitle")}
                          aria-label={tr("runs.deleteTitle")}
                          onClick={(e) => {
                            e.stopPropagation(); // 不触发整行回放
                            setDeleteError(false);
                            setConfirmRun(r);
                          }}
                          className={`shrink-0 rounded-md border p-1 opacity-0 transition-opacity group-hover:opacity-100 ${
                            runDeletable(r)
                              ? "border-line text-faint hover:border-red/50 hover:text-red"
                              : "cursor-not-allowed border-line text-faint/50"
                          }`}
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                        {/* 会话被删：仍保留一个 hover 才出现的禁用入口（可解释
                            「为什么打不开」），不再常驻——失败在创建会话之前的
                            运行则完全不渲染入口（见 noReplay）。 */}
                        {deleted && (
                          <span
                            className="shrink-0 cursor-not-allowed rounded-md border border-line px-1.5 py-px text-[10px] text-faint opacity-0 transition-opacity group-hover:opacity-100"
                            title={tr("runs.sessionDeleted")}
                          >
                            {tr("runs.open")}
                          </span>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 50 行/页分页（§3.5，与请求日志一致） */}
      {pages > 1 && (
        <div className="mt-2 flex items-center justify-end gap-2 text-xs text-muted">
          <button
            disabled={page === 0}
            onClick={() => setPage((p) => Math.max(0, p - 1))}
            className="rounded-lg border border-line px-2 py-1 disabled:opacity-40"
          >
            {tr("runs.prev")}
          </button>
          <span className="text-faint tabular-nums">
            {page + 1} / {pages}
          </span>
          <button
            disabled={page >= pages - 1}
            onClick={() => setPage((p) => Math.min(pages - 1, p + 1))}
            className="rounded-lg border border-line px-2 py-1 disabled:opacity-40"
          >
            {tr("runs.next")}
          </button>
        </div>
      )}
      {confirmRun && (
        <ConfirmModal
          title={tr("runs.deleteModalTitle")}
          message={
            confirmRun.session_id && confirmRun.session_missing !== true
              ? tr("runs.deleteModalMessage")
              : tr("runs.deleteModalRecordOnly")
          }
          confirmLabel={tr("runs.deleteModalConfirm")}
          onConfirm={() => void doDelete(confirmRun)}
          onCancel={() => setConfirmRun(null)}
        />
      )}
      {/* 错误详情 hover tooltip（摘要列触发；fixed 定位，不受表格裁剪） */}
      {tipEl}
    </div>
  );
}
