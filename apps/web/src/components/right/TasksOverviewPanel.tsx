"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import {
  Activity,
  AlarmClock,
  Bot,
  CalendarClock,
  ExternalLink,
  Flag,
  Hourglass,
  Link2,
  MessageSquare,
  PackageCheck,
  RefreshCw,
  RotateCcw,
  ScrollText,
  Workflow as WorkflowIcon,
  type LucideIcon,
} from "lucide-react";
import { useGinno } from "@/lib/store";
import { useLocale } from "next-intl";
import { ConfirmModal } from "@/components/ConfirmModal";
import { Toggle } from "@/components/ui/Toggle";
import { PANEL_PAD_X, PanelHeader } from "./PanelHeader";
import {
  archiveSubagentHistory,
  cleanupFeedback,
  cleanupSubagentHistory,
  DEFAULT_HISTORY_FILTERS,
  DEFAULT_HISTORY_SETTINGS,
  emptyHistoryPage,
  emptyTasksOverview,
  filterHistory,
  getHistorySettings,
  getSubagentHistory,
  HISTORY_PAGE_SIZE,
  HISTORY_RANGES,
  HISTORY_UNDO_TTL_S,
  hasHistoryFilter,
  mergeSkipped,
  partitionCleanable,
  rerunSubagentHistory,
  SUBAGENT_SOURCES,
  undoCleanupSubagentHistory,
  undoRemainingSeconds,
  updateHistorySettings,
  type HistoryCleanupResult,
  type HistoryError,
  type HistoryFilters,
  type SubagentHistoryPage,
  type HistorySettings,
  type HistorySkip,
  type HistoryRange,
  type SubagentHistoryItem,
  type SubagentSource,
} from "@/lib/api/tasksOverview";
import {
  formatNextFireAt,
  handleJumpTarget,
  handleKey,
  overviewPhaseGroups,
  overviewTotal,
  refreshTasksOverview,
  stopConfirmVariant,
  stopHandleWithRollback,
  subscribeTasksOverview,
  tasksOverviewSnapshot,
  type TaskHandle,
  type TaskPhase,
  type TasksOverviewState,
} from "@/lib/tasksOverview";

/** 三档分组头（执行中/等你处理/已排期）的图标。 */
const PHASE_ICON: Record<TaskPhase, LucideIcon> = {
  running: Activity,
  waiting: Hourglass,
  scheduled: CalendarClock,
};

/** 六类分组头的图标（lucide，贴暗色主题的既有 3.5–4px 线条密度）——
 * 三档分组后仍作为段内二级组头，保留六类的可识别性。 */
const GROUP_ICON: Record<TaskHandle["kind"], LucideIcon> = {
  turn: MessageSquare,
  schedule: AlarmClock,
  plan: Bot,
  run: WorkflowIcon,
  goal: Flag,
  delegation: Link2,
};

// ---- 已完成子代理历史（P2 任务中心）------------------------------------------
//
// 独立于上面三档「进行中」分组：历史只收终态子代理（成功/失败/取消），
// 进行中/等待中/排队中的句柄绝不进入历史、也绝不可清理（partitionCleanable
// 在客户端再兜一层）。清理 = 轻确认弹窗 → POST cleanup → 8 秒撤销条；部分
// 跳过按原因码逐条展示。所有视图状态收在 HistoryViewState（纯数据），组件
// 只做渲染与意图派发，node 环境 renderToStaticMarkup 可直接渲染状态矩阵。

const SELECT_CLS =
  "min-h-[var(--ui-action-h,28px)] min-w-0 max-w-full rounded-md border border-line bg-card px-1.5 text-[11px] text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet";
const ACT_CLS =
  "flex min-h-[var(--ui-action-h,28px)] shrink-0 items-center gap-1 rounded-md border border-line px-2 text-[11px] text-muted transition-colors hover:bg-card2 hover:text-txt disabled:cursor-not-allowed disabled:opacity-45 focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet";

export type HistoryNoticeKind = "done" | "nothing" | "partial";

export interface HistoryViewState {
  status: "loading" | "ready" | "error";
  page: SubagentHistoryPage;
  filters: HistoryFilters;
  offset: number;
  /** 已勾选的历史 id（只含可清理项）。 */
  selected: string[];
  /** 请求在途（清理/撤销/归档/重跑/保存设置共用一把锁，防连点）。 */
  busy: boolean;
  error: HistoryError | null;
  notice: { kind: HistoryNoticeKind; deleted: number; skipped: HistorySkip[] } | null;
  undo: { token: string; remaining: number; deleted: number } | null;
  settings: HistorySettings;
  settingsBusy: boolean;
  /** now（epoch 秒）由外部注入，SSR/测试可固定时间；缺省取系统时间。 */
  nowSec: number;
}

export interface HistoryViewActions {
  setFilters(patch: Partial<HistoryFilters>): void;
  setPage(offset: number): void;
  openConfirm(target: "all" | "selected"): void;
  toggleAll(checked: boolean): void;
  toggleOne(id: string, checked: boolean): void;
  undo(): void;
  dismissUndo(): void;
  dismissNotice(): void;
  archive(item: SubagentHistoryItem): void;
  rerun(item: SubagentHistoryItem): void;
  openSession(item: SubagentHistoryItem): void;
  openLogs(item: SubagentHistoryItem): void;
  openArtifacts(item: SubagentHistoryItem): void;
  toggleAutoArchive(next: boolean): void;
  retry(): void;
}

export function initialHistoryState(nowSec = Math.floor(Date.now() / 1000)): HistoryViewState {
  return {
    status: "loading",
    page: emptyHistoryPage(),
    filters: { ...DEFAULT_HISTORY_FILTERS },
    offset: 0,
    selected: [],
    busy: false,
    error: null,
    notice: null,
    undo: null,
    settings: { ...DEFAULT_HISTORY_SETTINGS },
    settingsBusy: false,
    nowSec,
  };
}

/** 历史数据的 state + 动作（组件壳）；渲染由 SubagentHistorySection 承担。
 *  返回 cleanup 供确认弹窗调用（清理需要同时读写 state，不能只给 actions）。 */
function useHistoryState(openSession: (sid: string) => void, openConfirm: (t: "all" | "selected") => void) {
  const [s, setS] = useState<HistoryViewState>(() => initialHistoryState());
  const patch = (p: Partial<HistoryViewState>) => setS((prev) => ({ ...prev, ...p }));
  // 最新快照的非响应式读：cleanup 的请求在途期间要读「点击那一刻」的筛选/勾选，
  // 走 ref 而不是在 setState updater 里做副作用（StrictMode 下 updater 会跑两遍 → 双发请求）。
  const sRef = useRef(s);
  sRef.current = s;

  const load = useCallback(async (f: HistoryFilters, offset: number) => {
    setS((prev) => ({ ...prev, status: prev.status === "ready" ? "ready" : "loading", busy: true, error: null }));
    try {
      const page = await getSubagentHistory(f, offset);
      setS((prev) => ({
        ...prev,
        status: "ready",
        busy: false,
        page,
        offset,
        // 翻页/改筛选清勾选：勾选只对当前页有意义，避免清理看不见的项。
        selected: [],
      }));
    } catch {
      setS((prev) => ({ ...prev, status: "error", busy: false, error: "loadFailed" }));
    }
  }, []);

  useEffect(() => {
    void load(DEFAULT_HISTORY_FILTERS, 0);
    getHistorySettings()
      .then((settings) => setS((prev) => ({ ...prev, settings })))
      .catch(() => {/* 旧 sidecar 无端点：保持默认关闭 */});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 撤销倒计时：每秒递减，归零即撤销条消失（token 在服务端同步过期）。
  const undoRemaining = s.undo?.remaining ?? 0;
  const undoToken = s.undo?.token ?? null;
  const undoTicking = undoRemaining > 0;
  useEffect(() => {
    if (!undoTicking) return;
    const id = setInterval(() => {
      setS((prev) => (prev.undo ? { ...prev, undo: { ...prev.undo, remaining: Math.max(0, prev.undo.remaining - 1) } } : prev));
    }, 1000);
    return () => clearInterval(id);
  }, [undoTicking, undoToken]);

  /** 执行清理（确认后调用）：乐观移除 + 撤销条，再回拉服务端真值；失败保留列表。 */
  const cleanup = useCallback((target: "all" | "selected") => {
    const prev = sRef.current;
    if (prev.busy) return;
    setS({ ...prev, busy: true, error: null, notice: null });
    const ids = target === "selected" ? prev.selected : undefined;
    void (async () => {
      try {
        const res = await cleanupSubagentHistory(prev.filters, ids);
        const pool = target === "selected" ? prev.selected : partitionCleanable(filterHistory(prev.page.items, prev.filters, prev.nowSec)).cleanable.map((i) => i.id);
        // 乐观移除：按请求集合摘前 deleted 个（服务端只回数量时的一致近似），真值随后回拉覆盖。
        const removed = new Set(pool.slice(0, Math.max(0, Math.min(res.deleted, pool.length))));
        setS((cur) => ({
          ...cur,
          busy: false,
          page: { ...cur.page, items: cur.page.items.filter((i) => !removed.has(i.id)), total: Math.max(0, cur.page.total - removed.size) },
          selected: [],
          notice: { kind: cleanupFeedback(res), deleted: res.deleted, skipped: res.skipped },
          undo: res.undo_token
            ? { token: res.undo_token, remaining: Math.min(res.undo_ttl_s ?? HISTORY_UNDO_TTL_S, HISTORY_UNDO_TTL_S), deleted: res.deleted }
            : null,
        }));
        void load(prev.filters, prev.offset);
      } catch {
        setS((cur) => ({ ...cur, busy: false, error: "cleanupFailed" }));
      }
    })();
  }, [load]);

  const actions: HistoryViewActions = useMemo(
    () => ({
      openConfirm,
      setFilters: (p) => void load({ ...s.filters, ...p }, 0),
      setPage: (offset) => void load(s.filters, offset),
      toggleAll: (checked) =>
        setS((prev) => ({
          ...prev,
          selected: checked ? partitionCleanable(filterHistory(prev.page.items, prev.filters, prev.nowSec)).cleanable.map((i) => i.id) : [],
        })),
      toggleOne: (id, checked) =>
        setS((prev) => ({ ...prev, selected: checked ? [...new Set([...prev.selected, id])] : prev.selected.filter((x) => x !== id) })),
      undo: () => {
        const u = s.undo;
        if (!u || s.busy) return;
        patch({ busy: true, error: null });
        undoCleanupSubagentHistory(u.token)
          .then(() => setS((prev) => ({ ...prev, undo: null, selected: [], notice: { kind: "done", deleted: 0, skipped: [] } })))
          .catch(() => patch({ error: "undoFailed" }))
          .finally(() => patch({ busy: false }));
      },
      dismissUndo: () => patch({ undo: null }),
      dismissNotice: () => patch({ notice: null }),
      archive: (item) => {
        if (s.busy) return;
        patch({ busy: true, error: null });
        archiveSubagentHistory(item.id)
          .then(() => setS((prev) => ({ ...prev, page: { ...prev.page, items: prev.page.items.map((i) => (i.id === item.id ? { ...i, archived: true } : i)) }, selected: prev.selected.filter((x) => x !== item.id) })))
          .catch(() => patch({ error: "archiveFailed" }))
          .finally(() => patch({ busy: false }));
      },
      rerun: (item) => {
        if (s.busy) return;
        patch({ busy: true, error: null });
        rerunSubagentHistory(item.id)
          .then((r) => {
            if (r.session_id) openSession(r.session_id);
            setS((prev) => ({ ...prev, notice: { kind: "done", deleted: 0, skipped: [] }, selected: [] }));
          })
          .catch(() => patch({ error: "rerunFailed" }))
          .finally(() => patch({ busy: false }));
      },
      openSession: (item) => {
        if (item.session_id) openSession(item.session_id);
      },
      openLogs: (item) => {
        // 日志入口：优先由壳层监听打开日志视图；监听不存在时退化为打开所属会话。
        window.dispatchEvent(new CustomEvent("ginno:open-subagent-log", { detail: { id: item.id, session_id: item.session_id ?? null } }));
        if (item.session_id) openSession(item.session_id);
      },
      openArtifacts: (item) => {
        window.dispatchEvent(new CustomEvent("ginno:open-subagent-artifacts", { detail: { id: item.id, session_id: item.session_id ?? null } }));
      },
      toggleAutoArchive: (next) => {
        if (s.settingsBusy) return;
        patch({ settingsBusy: true, error: null });
        updateHistorySettings({ auto_archive: next })
          .then((settings) => patch({ settings, settingsBusy: false }))
          .catch(() => patch({ settingsBusy: false, error: "settingsFailed" }));
      },
      retry: () => void load(s.filters, s.offset),
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [s.filters, s.offset, s.busy, s.settingsBusy, s.undo, openSession, openConfirm, load],
  );
  return { state: s, actions, cleanup } as const;
}

const HISTORY_STATUS_DOT: Record<SubagentHistoryItem["status"], string> = {
  success: "var(--st-ok)",
  failed: "var(--st-error)",
  cancelled: "var(--st-skipped)",
  running: "var(--st-running)",
  waiting: "var(--st-missed)",
  queued: "var(--st-planned)",
  unknown: "var(--st-skipped)",
};

function fmtDuration(sec: number | undefined): string {
  if (sec === undefined) return "";
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  if (m >= 60) return `${Math.floor(m / 60)}h ${m % 60}m`;
  return m ? `${m}m ${String(s % 60).padStart(2, "0")}s` : `${s}s`;
}

export function SubagentHistorySection({ state, actions, formatAt }: {
  state: HistoryViewState;
  actions: HistoryViewActions;
  /** epoch 秒 → 本地化时间（面板注入 formatNextFireAt(locale)，SSR 可固定）。 */
  formatAt: (epochSec: number) => string;
}) {
  const t = useTranslations("right.tasksOverview.history");
  const items = filterHistory(state.page.items, state.filters, state.nowSec);
  const { cleanable, skipped } = partitionCleanable(items);
  const cleanableIds = new Set(cleanable.map((i) => i.id));
  const allChecked = cleanable.length > 0 && cleanable.every((i) => state.selected.includes(i.id));
  const someChecked = cleanable.some((i) => state.selected.includes(i.id));
  const counts = state.page.counts;
  const pageStart = state.page.total === 0 ? 0 : state.offset + 1;
  const pageEnd = Math.min(state.offset + items.length, state.page.total);
  const canPrev = state.offset > 0 && !state.busy;
  const canNext = state.offset + HISTORY_PAGE_SIZE < state.page.total && !state.busy;
  const selectedCleanable = state.selected.filter((id) => cleanableIds.has(id)).length;
  const skippableRows = items.filter((i) => !cleanableIds.has(i.id));

  const select = (label: string, value: string, onChange: (v: string) => void, opts: Array<[string, string]>, testid: string) => (
    <label className="flex min-w-0 max-w-full flex-col gap-0.5 text-[10px] text-faint">
      <span className="truncate">{label}</span>
      <select
        aria-label={label}
        data-testid={testid}
        value={value}
        disabled={state.busy}
        onChange={(e) => onChange(e.target.value)}
        className={SELECT_CLS}
      >
        {opts.map(([v, l]) => (
          <option key={v} value={v}>{l}</option>
        ))}
      </select>
    </label>
  );

  return (
    <section className="mt-5 min-w-0" aria-labelledby="tasks-history-title" data-testid="tasks-history">
      <div className="mb-1.5 flex flex-wrap items-center gap-1.5 px-1">
        <PackageCheck className="h-3.5 w-3.5 shrink-0 text-muted" aria-hidden />
        <h3 id="tasks-history-title" className="text-[11px] font-semibold uppercase tracking-wide text-muted">{t("title")}</h3>
        <span className="rounded-full bg-card2 px-1.5 text-[10px] leading-4 tabular-nums text-muted" data-testid="tasks-history-total">{state.page.total}</span>
        <span className="ml-auto flex flex-wrap gap-1 text-[10px] tabular-nums" data-testid="tasks-history-counts">
          <span className="rounded-full px-1.5 leading-4 text-[color:var(--st-ok)]">{t("counts.success", { n: counts.success })}</span>
          <span className="rounded-full px-1.5 leading-4 text-[color:var(--st-error)]">{t("counts.failed", { n: counts.failed })}</span>
          <span className="rounded-full px-1.5 leading-4 text-muted">{t("counts.cancelled", { n: counts.cancelled })}</span>
        </span>
      </div>

      {/* 筛选条：智能体 / 团队 / 来源 / 时间范围，flex-wrap 保证窄屏不横溢出 */}
      <div className="mb-2 grid grid-cols-2 gap-1.5 px-1 min-[420px]:grid-cols-4" data-testid="tasks-history-filters">
        {select(t("filter.agent"), state.filters.agentId ?? "", (v) => actions.setFilters({ agentId: v || null }),
          [[String(""), t("filter.all")], ...state.page.agents.map((a) => [a.id, a.name] as [string, string])], "tasks-history-filter-agent")}
        {select(t("filter.team"), state.filters.teamId ?? "", (v) => actions.setFilters({ teamId: v || null }),
          [[String(""), t("filter.all")], ...state.page.teams.map((a) => [a.id, a.name] as [string, string])], "tasks-history-filter-team")}
        {select(t("filter.source"), state.filters.source ?? "", (v) => actions.setFilters({ source: (v || null) as SubagentSource | null }),
          [[String(""), t("filter.all")], ...SUBAGENT_SOURCES.map((s) => [s, t(`sources.${s}`)] as [string, string])], "tasks-history-filter-source")}
        {select(t("filter.range"), state.filters.range, (v) => actions.setFilters({ range: v as HistoryRange }),
          HISTORY_RANGES.map((r) => [r, t(`ranges.${r}`)] as [string, string]), "tasks-history-filter-range")}
      </div>

      {state.error && (
        <div role="alert" className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-red/40 bg-red/10 px-2.5 py-1.5 text-[11px] text-red" data-testid="tasks-history-error">
          <span>{t(`errors.${state.error as HistoryError}`)}</span>
          {state.status === "error" && (
            <button type="button" onClick={actions.retry} className="shrink-0 rounded-md border border-red/40 px-2 py-0.5 text-[11px] hover:bg-red/10 focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet">{t("retry")}</button>
          )}
        </div>
      )}
      {state.status === "loading" && (
        <div className="mb-2 rounded-md border border-line bg-card2 px-2.5 py-1.5 text-[11px] text-faint" aria-busy="true" data-testid="tasks-history-loading">{t("loading")}</div>
      )}

      {/* 工具条：全选 + 清理已完成 + 清理选中（进行中/等待/排队不可清理——不在历史集合内） */}
      {state.status === "ready" && items.length > 0 && (
        <div className="mb-1.5 flex flex-wrap items-center gap-1.5 px-1" data-testid="tasks-history-toolbar">
          <label className="flex min-w-0 items-center gap-1 text-[11px] text-muted">
            <input
              type="checkbox"
              data-testid="tasks-history-select-all"
              checked={allChecked}
              ref={(el) => { if (el) el.indeterminate = someChecked && !allChecked; }}
              disabled={state.busy || cleanable.length === 0}
              onChange={(e) => actions.toggleAll(e.target.checked)}
              className="h-3.5 w-3.5 accent-[var(--ui-accent,var(--accent)]"
            />
            <span className="truncate">{t("selectAll")}</span>
          </label>
          <button type="button" data-testid="tasks-history-cleanup-all" disabled={state.busy || cleanable.length === 0} onClick={() => actions.openConfirm("all")} className={ACT_CLS}>
            <PackageCheck className="h-3 w-3" aria-hidden /> {t("cleanupAll", { n: cleanable.length })}
          </button>
          <button type="button" data-testid="tasks-history-cleanup-selected" disabled={state.busy || selectedCleanable === 0} onClick={() => actions.openConfirm("selected")} className={ACT_CLS}>
            {t("cleanupSelected", { n: selectedCleanable })}
          </button>
        </div>
      )}

      {/* 清理反馈 + 部分跳过原因 */}
      {state.notice && (
        <div role="status" className={`mb-2 rounded-md border px-2.5 py-1.5 text-[11px] ${state.notice.kind === "partial" ? "border-[color:var(--st-missed)] bg-card2 text-txt" : "border-line bg-card2 text-muted"}`} data-testid="tasks-history-notice">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>{state.notice.deleted === 0 && state.notice.kind === "nothing" ? t("notice.nothing") : t(`notice.${state.notice.kind}`, { n: state.notice.deleted })}</span>
            <button type="button" onClick={actions.dismissNotice} aria-label={t("dismiss")} className="rounded px-1 text-faint hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet">✕</button>
          </div>
          {state.notice.skipped.length > 0 && (
            <ul className="mt-1 space-y-0.5 text-faint" data-testid="tasks-history-skipped">
              {state.notice.skipped.map((sk) => (
                <li key={sk.id} className="truncate" title={sk.id}>· {t(`skipped.${sk.reason}`, { id: sk.id })}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      {/* 8 秒撤销条 */}
      {state.undo && state.undo.remaining > 0 && (
        <div role="status" aria-live="polite" className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-violet/50 bg-violet/10 px-2.5 py-1.5 text-[11px] text-txt" data-testid="tasks-history-undo">
          <span className="min-w-0 truncate">{t("undo.banner", { n: state.undo.deleted, s: state.undo.remaining })}</span>
          <span className="flex shrink-0 items-center gap-1">
            <button type="button" data-testid="tasks-history-undo-btn" disabled={state.busy} onClick={actions.undo} className={`${ACT_CLS} border-violet text-violet hover:bg-violet/10`}>
              <RotateCcw className="h-3 w-3" aria-hidden /> {t("undo.btn")}
            </button>
            <button type="button" onClick={actions.dismissUndo} aria-label={t("dismiss")} className="rounded px-1 text-faint hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet">✕</button>
          </span>
        </div>
      )}

      {state.status === "ready" && items.length === 0 && (
        <div className="px-1 py-4 text-center text-[11px] text-faint" data-testid="tasks-history-empty">
          {hasHistoryFilter(state.filters) ? t("emptyFiltered") : t("empty")}
        </div>
      )}

      <ul className="min-w-0 space-y-0.5" aria-label={t("title")}>
        {items.map((it) => {
          const ok = cleanableIds.has(it.id);
          const checked = state.selected.includes(it.id);
          const meta = [
            it.agent_name ?? (it.agent_id ? t("meta.agentId", { id: it.agent_id }) : null),
            it.team_name ?? null,
            t(`sources.${it.source}`),
            it.ended_at !== undefined ? formatAt(it.ended_at) : null,
            fmtDuration(it.duration_s),
          ].filter(Boolean);
          return (
            <li
              key={it.id}
              className="flex min-w-0 flex-wrap items-start gap-2 rounded-md px-2 py-2 transition-colors hover:bg-card/60"
              data-testid="tasks-history-item"
              data-id={it.id}
              data-status={it.status}
              data-cleanable={ok ? "true" : "false"}
            >
              <input
                type="checkbox"
                aria-label={t("selectItem", { title: it.title })}
                data-testid="tasks-history-item-select"
                checked={checked}
                disabled={state.busy || !ok}
                title={ok ? undefined : t(`skipped.${it.archived ? "archived" : "running"}`, { id: it.id })}
                onChange={(e) => actions.toggleOne(it.id, e.target.checked)}
                className="mt-1 h-3.5 w-3.5 shrink-0 accent-[var(--ui-accent,var(--accent)]"
              />
              <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: HISTORY_STATUS_DOT[it.status] }} aria-hidden />
              <div className="min-w-0 flex-1 basis-24">
                {it.session_id ? (
                  <button
                    type="button"
                    onClick={() => actions.openSession(it)}
                    title={it.title}
                    aria-label={t("openTitle", { title: it.title })}
                    className="block w-full truncate rounded text-left text-[12.5px] leading-5 text-txt hover:text-blue hover:underline focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue"
                  >
                    {it.title}
                  </button>
                ) : (
                  <div className="truncate text-[12.5px] leading-5 text-txt" title={it.title}>{it.title}</div>
                )}
                <div className="mt-0.5 flex min-w-0 flex-wrap items-center gap-x-1 text-[11px] text-faint">
                  <span className="rounded px-1 text-[10px] leading-4" style={{ color: HISTORY_STATUS_DOT[it.status] }}>{t(`status.${it.status}`)}</span>
                  {it.archived && <span className="rounded bg-card2 px-1 text-[10px] leading-4 text-muted">{t("archived")}</span>}
                  <span className="min-w-0 truncate">{meta.join(" · ")}</span>
                  {it.detail && <span className="min-w-0 basis-full truncate" title={it.detail}>{it.detail}</span>}
                </div>
              </div>
              {/* 行内动作：归档 / 日志 / 产物 / 重新运行——按钮互为兄弟，不嵌套 */}
              <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label={t("actions.label", { title: it.title })}>
                <button type="button" data-testid="tasks-history-archive" disabled={state.busy || it.archived} onClick={() => actions.archive(it)} title={t("actions.archive")} aria-label={t("actions.archive")} className={ACT_CLS}>
                  <PackageCheck className="h-3 w-3" aria-hidden /> <span className="hidden sm:inline">{t("actions.archive")}</span>
                </button>
                {it.has_log && (
                  <button type="button" data-testid="tasks-history-logs" onClick={() => actions.openLogs(it)} title={t("actions.logs")} aria-label={t("actions.logs")} className={ACT_CLS}>
                    <ScrollText className="h-3 w-3" aria-hidden /> <span className="hidden sm:inline">{t("actions.logs")}</span>
                  </button>
                )}
                {it.has_artifacts && (
                  <button type="button" data-testid="tasks-history-artifacts" onClick={() => actions.openArtifacts(it)} title={t("actions.artifacts")} aria-label={t("actions.artifacts")} className={ACT_CLS}>
                    <Link2 className="h-3 w-3" aria-hidden /> <span className="hidden sm:inline">{t("actions.artifacts")}</span>
                  </button>
                )}
                <button type="button" data-testid="tasks-history-rerun" disabled={state.busy} onClick={() => actions.rerun(it)} title={t("actions.rerun")} aria-label={t("actions.rerun")} className={ACT_CLS}>
                  <RefreshCw className="h-3 w-3" aria-hidden /> <span className="hidden sm:inline">{t("actions.rerun")}</span>
                </button>
              </div>
            </li>
          );
        })}
      </ul>
      {/* 当前页里不可清理的项（进行中/等待/排队/已归档）：原因常驻可见，不只靠置灰 */}
      {skippableRows.length > 0 && (
        <ul className="mt-1 space-y-0.5 px-2 text-[10px] text-faint" data-testid="tasks-history-skipped-rows">
          {skippableRows.map((it) => (
            <li key={it.id} className="truncate">{t(`skipped.${it.archived ? "archived" : "running"}`, { id: it.id })}</li>
          ))}
        </ul>
      )}

      {/* 分页 */}
      {state.status === "ready" && state.page.total > 0 && (
        <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1.5 px-1 text-[11px] text-faint" data-testid="tasks-history-pager">
          <span className="tabular-nums">{t("pager.range", { a: pageStart, b: pageEnd, n: state.page.total })}</span>
          <span className="flex items-center gap-1">
            <button type="button" data-testid="tasks-history-prev" disabled={!canPrev} onClick={() => actions.setPage(Math.max(0, state.offset - HISTORY_PAGE_SIZE))} className={ACT_CLS}>{t("pager.prev")}</button>
            <button type="button" data-testid="tasks-history-next" disabled={!canNext} onClick={() => actions.setPage(state.offset + HISTORY_PAGE_SIZE)} className={ACT_CLS}>{t("pager.next")}</button>
          </span>
        </div>
      )}

      {/* 自动归档设置卡：默认关闭；7 天归档 / 30 天保留说明常驻 */}
      <div className="mt-3 rounded-lg border border-line bg-card2 px-2.5 py-2" data-testid="tasks-history-settings">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="text-[12px] font-medium text-txt">{t("autoArchive.title")}</div>
            <div className="mt-0.5 text-[11px] leading-relaxed text-faint" data-testid="tasks-history-settings-desc">
              {t("autoArchive.desc", { archiveDays: state.settings.archive_after_days, retainDays: state.settings.retain_days })}
            </div>
          </div>
          <Toggle
            checked={state.settings.auto_archive}
            pending={state.settingsBusy}
            onChange={actions.toggleAutoArchive}
            label={t("autoArchive.title")}
          />
        </div>
      </div>
    </section>
  );
}

const EMPTY = emptyTasksOverview();

/**
 * 右栏「运行」tab（tasks-overview 方案 §2.2 + 2026-11-21 分类修订）：
 * 按「执行中 / 等你处理 / 已排期」三档分组（phase 服务端真源判定，前端不
 * 猜测），段内保留原六类组头/计数/动作。数据来自 lib/tasksOverview 的模块
 * 级 hub（30s 轮询 + 进 tab 即拉），组件只做渲染与意图派发——分组/计数/
 * 停止回滚逻辑都在 lib 层，node 环境可测。
 *
 * 键盘交互（同日修订）：行不再是可点击 div（按钮嵌在可点击容器里属于嵌套
 * 交互，屏幕阅读器/Tab 遍历都会踩坑）。跳转 affordance 收敛到标题——标题
 * 有跳转目标时渲染为真正的 <button>（可 Tab、Enter 触发），DOM 序在停止
 * 按钮之前；无跳转目标时退化为纯文本，不渲染假按钮。原「查看」按钮退役，
 * 其职能由标题导航控件承担。
 */
export function TasksOverviewPanel() {
  const g = useGinno();
  const router = useRouter();
  const locale = useLocale();
  const t = useTranslations("right.tasksOverview");
  // hub 订阅：面板挂载即拉一次（首个订阅者触发），30s 轮询由 hub 统一管理。
  const [snap, setSnap] = useState<TasksOverviewState | null>(() => tasksOverviewSnapshot());
  const [confirmTarget, setConfirmTarget] = useState<TaskHandle | null>(null);
  const [stoppingIds, setStoppingIds] = useState<Set<string>>(new Set());
  const [stopError, setStopError] = useState<string | null>(null);
  const [historyConfirm, setHistoryConfirm] = useState<"all" | "selected" | null>(null);

  useEffect(() => subscribeTasksOverview(setSnap), []);

  const data = snap?.data ?? EMPTY;
  const phases = useMemo(() => overviewPhaseGroups(data), [data]);
  const total = useMemo(() => overviewTotal(data), [data]);
  // 三态判据（2026-11-21 契约修订）：未加载（loading/从未成功且失败）、
  // 拉取失败但保留旧数据（stale）、确认真空（ok 且零条）——空态🎉只属于
  // 「成功拉到且确实没有活动」，失败绝不能伪装成「没有任务在跑」。
  const loaded = snap?.loaded === true;
  const fetchOk = snap?.ok === true;
  const firstLoading = (snap?.loading ?? false) && !loaded;
  const neverLoaded = !loaded && !firstLoading;
  const showStale = loaded && !fetchOk;
  const showEmpty = loaded && fetchOk && phases.length === 0;

  /** 标题导航控件 / 原查看按钮：跳对应会话（open_session 意图）或 workflow 面板。 */
  const openHandle = (h: TaskHandle) => {
    const target = handleJumpTarget(h);
    if (!target) return;
    if (target.type === "workflow") {
      // 与 AppShell 的 __ginnoOpenWorkflowRun 同语义：回工作区 + 开 workflow tab。
      if (window.location.pathname !== "/") router.push("/");
      g.setRightTab("workflow");
      g.setRightPanelOpen(true);
      return;
    }
    if (target.type === "schedule") {
      if (window.location.pathname !== "/scheduled") router.push("/scheduled");
      return;
    }
    // open_session 意图：setActiveSession + 回工作区 + focus-latest（AppShell
    // 通知点击/deep link 同款三步，ChatStream 据此吸底滚动）。
    g.setActiveSession(target.sid);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: target.sid }));
  };

  /** 历史项 → 所属会话（与标题导航同款三步）。 */
  const openHistorySession = useCallback((sid: string) => {
    g.setActiveSession(sid);
    if (window.location.pathname !== "/") router.push("/");
    window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: sid }));
  }, [g, router]);
  const { state: history, actions: historyActions, cleanup: runCleanup } = useHistoryState(openHistorySession, setHistoryConfirm);

  /** 确认后的停止：乐观移除（hub 内完成）→ 失败回滚重拉 + 错误条。 */
  const doStop = (h: TaskHandle) => {
    const key = handleKey(h);
    setStoppingIds((prev) => new Set(prev).add(key));
    setStopError(null);
    stopHandleWithRollback(h)
      .catch(() => setStopError(t("stopFailed", { title: h.title })))
      .finally(() => {
        setStoppingIds((prev) => {
          const next = new Set(prev);
          next.delete(key);
          return next;
        });
      });
  };

  return (
    <div className="flex h-full flex-col" data-testid="tasks-overview-panel">
      <PanelHeader
        title={t("title")}
        count={total > 0 ? total : undefined}
        countLabel={t("totalLabel", { n: total })}
        actions={
          <button
            onClick={() => void refreshTasksOverview()}
            title={t("refresh")}
            aria-label={t("refresh")}
            data-testid="tasks-overview-refresh"
            className="[@media(pointer:coarse)]:min-h-[var(--ui-touch-target,44px)] [@media(pointer:coarse)]:min-w-[var(--ui-touch-target,44px)] flex min-h-[var(--ui-action-h,28px)] items-center gap-1 rounded-md px-2 text-[11px] text-muted transition-colors hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet"
          >
            <RefreshCw className="h-3 w-3" /> {t("refresh")}
          </button>
        }
      />

      {stopError && (
        <div
          className={`mb-2 ${PANEL_PAD_X} rounded-md border border-red/40 bg-red/10 px-2.5 py-1.5 text-[11px] text-red`}
          data-testid="tasks-overview-stop-error"
        >
          {stopError}
        </div>
      )}
      {firstLoading && (
        <div
          className={`mb-2 ${PANEL_PAD_X} rounded-md border border-line bg-card2 px-2.5 py-1.5 text-[11px] text-faint`}
          data-testid="tasks-overview-loading"
        >
          {t("loading")}
        </div>
      )}
      {neverLoaded && (
        <div
          className={`mb-2 ${PANEL_PAD_X} flex items-center justify-between gap-2 rounded-md border border-red/40 bg-red/10 px-2.5 py-1.5 text-[11px] text-red`}
          data-testid="tasks-overview-load-error"
        >
          <span>{t("firstLoadFailed")}</span>
          <button
            onClick={() => void refreshTasksOverview()}
            className="shrink-0 rounded-md border border-red/40 px-2 py-0.5 text-[11px] transition-colors hover:bg-red/10"
          >
            {t("retry")}
          </button>
        </div>
      )}
      {showStale && (
        <div
          className={`mb-2 ${PANEL_PAD_X} flex items-center justify-between gap-2 rounded-md border border-line bg-card2 px-2.5 py-1.5 text-[11px] text-faint`}
          data-testid="tasks-overview-stale"
        >
          <span>{t("loadFailed")}</span>
          <button
            onClick={() => void refreshTasksOverview()}
            className="shrink-0 rounded-md border border-line px-2 py-0.5 text-[11px] text-muted transition-colors hover:bg-card2 hover:text-txt"
          >
            {t("retry")}
          </button>
        </div>
      )}

      <div className={`flex-1 space-y-4 pb-4 ${PANEL_PAD_X}`}>
        {showEmpty && (
          <div
            className="px-1 py-12 text-center text-xs text-faint"
            data-testid="tasks-overview-empty"
          >
            <div className="mb-2 text-2xl">🎉</div>
            {t("empty")}
          </div>
        )}
        {phases.map((ph) => {
          const PIc = PHASE_ICON[ph.phase];
          return (
            <section key={ph.phase} data-phase={ph.phase}>
              {/* 三档段头：执行中 / 等你处理 / 已排期 + 段计数 */}
              <div className="mb-1.5 flex items-center gap-1.5 px-1" data-testid={`tasks-overview-phase-${ph.phase}`}>
                <PIc className="h-3.5 w-3.5 text-muted" />
                <span className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                  {t(`phases.${ph.phase}`)}
                </span>
                <span
                  className="rounded-full bg-card2 px-1.5 text-[10px] leading-4 tabular-nums text-muted"
                  data-testid={`tasks-overview-phase-count-${ph.phase}`}
                >
                  {ph.total}
                </span>
              </div>
              {ph.groups.map((grp) => {
                const Ic = GROUP_ICON[grp.kind];
                return (
                  <div key={grp.kind} className="mb-2.5 ml-2.5" data-group={grp.kind}>
                    <div className="mb-1 flex items-center gap-1.5 px-1">
                      <Ic className="h-3 w-3 text-faint" />
                      <span className="text-[11px] font-medium tracking-wide text-faint">
                        {t(`groups.${grp.kind}`)}
                      </span>
                      <span
                        className="rounded-full bg-card2 px-1.5 text-[10px] leading-4 tabular-nums text-muted"
                        data-testid={`tasks-overview-count-${grp.kind}`}
                      >
                        {grp.items.length}
                      </span>
                    </div>
                    <div className="space-y-0.5">
                      {grp.items.map((h) => {
                        const jump = handleJumpTarget(h);
                        const stopping = stoppingIds.has(handleKey(h));
                        const stopDisabled = h.stoppable === false;
                        const stopHint = h.stop_hint || t("notStoppable");
                        // schedule 行：下次触发（epoch 秒 → 本地语言/时区）+ 周期
                        // （后端 detail：每天 08:00 / 每周三 …）同时显示。
                        const fireLabel =
                          grp.kind === "schedule" && h.next_fire_at
                            ? t("nextFire", { at: formatNextFireAt(h.next_fire_at, locale) })
                            : null;
                        return (
                          /* 行容器刻意不带 onClick：跳转走标题导航控件、停止走
                             停止按钮——可交互元素不嵌套，Tab 序 = 视觉序。 */
                          <div
                            key={handleKey(h)}
                            className={`flex items-start gap-2 rounded-md px-2 py-2 transition-colors hover:bg-card/60 ${
                              stopping ? "pointer-events-none opacity-45" : ""
                            }`}
                            data-testid={`tasks-overview-item-${h.kind}`}
                            data-handle-id={h.id}
                            data-phase={h.phase}
                          >
                            <span
                              className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full"
                              style={{
                                background:
                                  h.phase === "waiting"
                                    ? "var(--st-missed)" // 琥珀：等人（同 workflow human badge 的警示档）
                                    : h.phase === "scheduled"
                                      ? "var(--st-planned)" // 浅蓝：已排期待触发
                                      : "var(--st-running)",
                              }}
                              aria-hidden
                            />
                            <div className="min-w-0 flex-1">
                              {/* 标题 = 导航控件：真正可 Tab / Enter（原生 button），
                                  DOM 序在停止按钮之前；无跳转目标时为纯文本。 */}
                              {jump ? (
                                <button
                                  type="button"
                                  onClick={() => openHandle(h)}
                                  title={h.title}
                                  aria-label={t("openTitle", { title: h.title })}
                                  className="[@media(pointer:coarse)]:min-h-[var(--ui-touch-target,44px)] [@media(pointer:coarse)]:min-w-[var(--ui-touch-target,44px)] block w-full truncate rounded text-left text-[12.5px] leading-5 text-txt transition-colors hover:text-blue hover:underline focus-visible:outline focus-visible:outline-1 focus-visible:outline-blue"
                                >
                                  {h.title}
                                </button>
                              ) : (
                                <div className="truncate text-[12.5px] leading-5 text-txt" title={h.title}>
                                  {h.title}
                                </div>
                              )}
                              <div className="mt-0.5 truncate text-[11px] text-faint">
                                {fireLabel}
                                {fireLabel && h.detail && <span className="mx-1">·</span>}
                                {h.detail}
                                {!jump && (
                                  <span className="ml-1.5 inline-flex items-center gap-0.5">
                                    <ExternalLink className="h-2.5 w-2.5" />
                                    {t("external")}
                                  </span>
                                )}
                              </div>
                            </div>
                            {/* stoppable=false：置灰 + title 显示 stop_hint（方案 §2.1 安全边界）。
                                行容器不带点击层，按钮事件无需拦截冒泡。 */}
                            <button
                              onClick={() => {
                                if (!stopDisabled) setConfirmTarget(h);
                              }}
                              disabled={stopDisabled}
                              title={stopDisabled ? stopHint : t(`stopBtn.${grp.kind}`)}
                              className={`[@media(pointer:coarse)]:min-h-[var(--ui-touch-target,44px)] [@media(pointer:coarse)]:min-w-[var(--ui-touch-target,44px)] flex min-h-[var(--ui-action-h,28px)] shrink-0 items-center rounded-md px-2 text-[11px] transition-colors focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet ${
                                stopDisabled
                                  ? "cursor-not-allowed text-faint"
                                  : "text-muted hover:bg-red/10 hover:text-red"
                              }`}
                              data-testid={`tasks-overview-stop-${h.kind}`}
                            >
                              {t(`stopBtn.${grp.kind}`)}
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                );
              })}
            </section>
          );
        })}
        <SubagentHistorySection
          state={history}
          actions={historyActions}
          formatAt={(sec) => formatNextFireAt(sec, locale)}
        />
      </div>

      {/* 清理已完成：轻确认（可 8 秒撤销，故不写「不可撤销」） */}
      {historyConfirm && (
        <ConfirmModal
          title={t(`history.confirmTitle.${historyConfirm}`)}
          message={
            historyConfirm === "selected"
              ? t("history.confirmBodySelected", { n: history.selected.length })
              : t("history.confirmBodyAll")
          }
          confirmLabel={t(`history.cleanupBtn.${historyConfirm}`)}
          onConfirm={() => {
            const target = historyConfirm;
            setHistoryConfirm(null);
            runCleanup(target);
          }}
          onCancel={() => setHistoryConfirm(null)}
        />
      )}

      {/* 停止薄确认：schedule=暂停可恢复，其余=不可撤销（文案分支见方案 §2.2） */}
      {confirmTarget && (
        <ConfirmModal
          title={t(`confirmTitle.${confirmTarget.kind}`)}
          message={
            stopConfirmVariant(confirmTarget.kind) === "pause"
              ? t("confirmBodyPause", { title: confirmTarget.title })
              : t("confirmBodyIrreversible", { title: confirmTarget.title })
          }
          confirmLabel={t(`stopBtn.${confirmTarget.kind}`)}
          onConfirm={() => {
            const h = confirmTarget;
            setConfirmTarget(null);
            doStop(h);
          }}
          onCancel={() => setConfirmTarget(null)}
        />
      )}
    </div>
  );
}
