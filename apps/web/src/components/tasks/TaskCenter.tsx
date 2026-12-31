"use client";

/**
 * 任务中心（background-tasks-design.md §6.2，实现形态改为路由页——仓库全局
 * 视图的惯例，见设计文档 §12 偏差记录）。Running 置顶 + Recent 分组；选中
 * 任务展开日志视图（offset 增量跟随）。无 New Task 入口（评审决策 3）。
 *
 * 公共任务中心与智能体标签（agent-product-review P13 §8.2）：
 * - 列表默认是全部获准查看的任务（跨会话/智能体/团队同一范围）；每行与详情
 *   带「发起智能体」标签，点标签按稳定身份（agent_id / team_id）筛选，显式
 *   清除回到全部；筛选只过滤本列表，状态分组与排序不变；
 * - 筛选与分页都在服务端完成（先筛选再分页）；头部把「全局运行数」与「列表
 *   结果数」分开标注——侧栏运行数量仍按全局口径（SidebarFooter 未改）；
 * - 列表可见性不授予额外权限：停止/删除/日志仍走既有端点与门禁。
 *
 * 打开期间 2s 轮询（任务天然跨 session，无 per-task WS 可订阅）。失败保留上
 * 次数据（断线不误显空态），重连后按任务 ID 去重。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronLeft, ChevronRight, Loader2, RefreshCw, Square, TerminalSquare, Trash2, X } from "lucide-react";
import { useTranslations } from "next-intl";
import {
  getTask,
  listTasksPage,
  removeTask,
  stopTask,
  taskLogs,
  type TaskOriginFacet,
  type TaskPage,
  type TaskRecord,
} from "@/lib/runtime";
import {
  buildTaskQuery,
  dedupeTasks,
  facetCountLabel,
  facetFilter,
  groupTasks,
  hasAnyFilter,
  isFacetActive,
  isTaskOriginActive,
  originLabel,
  TASK_PAGE_SIZE,
  taskOriginFilter,
  toggleOriginFilter,
  type OriginFilter,
  type StatusFilter,
  type Tr,
} from "@/lib/taskCenter";
import { TaskOriginFacetChip, TaskOriginTag } from "./TaskOriginTag";
import { TaskSourceSessionTag } from "./TaskSourceSessionTag";

function fmtElapsed(startedAt: number | null | undefined): string {
  if (!startedAt) return "";
  const s = Math.max(0, Math.floor(Date.now() / 1000 - startedAt));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${String(sec).padStart(2, "0")}s`;
  return `${sec}s`;
}

function statusColor(t: TaskRecord): string {
  if (t.status === "running") return "var(--st-running)";
  if (t.status === "finished") return t.exit_code === 0 ? "var(--st-ok)" : "var(--st-error)";
  if (t.status === "interrupted" || t.status === "timeout") return "var(--st-missed)";
  return "var(--st-skipped)";
}

function statusLabel(tr: Tr, t: TaskRecord): string {
  if (t.status === "finished") return t.exit_code === 0 ? tr("exit0") : tr("exitN", { n: t.exit_code ?? "?" });
  return tr(t.status === "running" ? "running" : t.status === "stopped" ? "stopped"
    : t.status === "timeout" ? "timeout" : t.status === "interrupted" ? "interrupted" : "failedStart");
}

/** 单任务行 + 展开的日志视图（跟随到底部，offset 增量拉取）。
 * 行头不是一个大 button：主区域（选择/展开）与发起人标签是兄弟 button，
 * 避免 button 嵌套，键盘可分别到达。 */
function TaskRow({ task, selected, onSelect, originActive, onOriginClick, tr }: {
  task: TaskRecord; selected: boolean; onSelect: () => void;
  originActive: boolean; onOriginClick: () => void;
  tr: Tr;
}) {
  const [lines, setLines] = useState<string[]>([]);
  const [offset, setOffset] = useState(-1);
  const [follow, setFollow] = useState(true);
  const [busy, setBusy] = useState(false);
  const logRef = useRef<HTMLPreElement>(null);

  useEffect(() => {
    if (!selected) return;
    let stop = false;
    const pull = async () => {
      try {
        const res = await taskLogs(task.id, offset < 0 ? { tail: 200 } : { offset });
        if (stop) return;
        if (offset < 0) {
          setLines(res.lines);
          setOffset(res.total);
        } else if (res.lines.length) {
          setLines((prev) => [...prev, ...res.lines].slice(-2000));
          setOffset(res.total);
        }
      } catch { /* transient */ }
    };
    void pull();
    const id = task.status === "running" ? setInterval(pull, 2000) : undefined;
    return () => { stop = true; if (id) clearInterval(id); };
  }, [selected, task.status, task.id, offset]);

  useEffect(() => {
    if (follow && logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [lines, follow]);

  const running = task.status === "running";

  return (
    <div
      className={`mb-1.5 overflow-hidden rounded-xl border bg-card ${selected ? "border-violet" : "border-line"}`}
      data-testid="task-row"
      data-task-id={task.id}
    >
      <div className="flex items-center gap-2 pr-3">
        <button onClick={onSelect} className="flex min-w-0 flex-1 items-center gap-2.5 py-2 pl-3 text-left" aria-expanded={selected}>
          {selected ? <ChevronDown className="h-3.5 w-3.5 shrink-0 text-faint" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0 text-faint" />}
          <span
            className={`h-2 w-2 shrink-0 rounded-full ${running ? "animate-pulse" : ""}`}
            style={{ background: statusColor(task) }}
            aria-hidden="true"
          />
          <div className="min-w-0 flex-1">
            <div className="truncate text-[13px] font-semibold">{task.title || task.id}</div>
            <div className="truncate font-mono text-[11px] text-faint">$ {task.command}</div>
          </div>
        </button>
        <div className="flex min-w-0 shrink-0 flex-col items-end gap-1">
          <div className="shrink-0 text-right">
            <div className="font-mono text-[10.5px] tabular-nums text-faint">
              {running ? fmtElapsed(task.started_at) : task.dur || ""}
            </div>
            <div className="text-[11px]" style={{ color: statusColor(task) }}>{statusLabel(tr, task)}</div>
          </div>
          <div className="flex min-w-0 flex-wrap items-center justify-end gap-1">
            <TaskSourceSessionTag session={task.source_session} tr={tr} />
            <TaskOriginTag origin={task.origin} active={originActive} onClick={onOriginClick} tr={tr} />
          </div>
        </div>
      </div>
      {selected && (
        <div className="border-t border-line">
          <pre ref={logRef} className="max-h-56 overflow-y-auto whitespace-pre-wrap break-all bg-base/40 px-3 py-2 font-mono text-[10.5px] leading-relaxed text-muted">
            {lines.length ? lines.join("\n") : tr("noOutput")}
          </pre>
          <div className="flex flex-wrap items-center gap-2 px-3 py-2">
            <span className="inline-flex items-center gap-1.5 text-[11px] text-faint">
              {tr("originLabel")}
              <TaskOriginTag origin={task.origin} onClick={onOriginClick} active={originActive} tr={tr} />
            </span>
            <span className="inline-flex items-center gap-1.5 text-[11px] text-faint">
              {tr("sessionLabel")}
              <TaskSourceSessionTag session={task.source_session} tr={tr} showEmpty />
            </span>
            {running ? (
              <button
                disabled={busy}
                onClick={async () => { setBusy(true); try { await stopTask(task.id); } catch {} setBusy(false); }}
                className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:border-rose-500 hover:text-rose-400 disabled:opacity-50"
              >
                <Square className="h-3 w-3" /> {tr("stop")}
              </button>
            ) : (
              <button
                disabled={busy}
                onClick={async () => { setBusy(true); try { await removeTask(task.id); } catch {} setBusy(false); }}
                className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:border-rose-500 hover:text-rose-400 disabled:opacity-50"
              >
                <Trash2 className="h-3 w-3" /> {tr("remove")}
              </button>
            )}
            <label className="ml-auto flex cursor-pointer select-none items-center gap-1.5 text-[11px] text-muted">
              <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} className="accent-violet" />
              {tr("follow")}
            </label>
            <span className="font-mono text-[10.5px] text-faint">{task.id} · {((task.log_bytes || 0) / 1024).toFixed(0)} KB</span>
          </div>
        </div>
      )}
    </div>
  );
}

export function TaskCenter({ target = null }: { target?: string | null }) {
  const tr = useTranslations("tasks");
  const trLoose = tr as unknown as Tr;
  const [page, setPage] = useState<TaskPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [origin, setOrigin] = useState<OriginFilter>(null);
  const [status, setStatus] = useState<StatusFilter>(null);
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(target);
  const [visit, setVisit] = useState(0);
  const [outside, setOutside] = useState<TaskRecord | null>();
  const center = useRef<HTMLDivElement>(null);
  const revealed = useRef(-1);
  const seq = useRef(0);

  const refresh = useCallback(async () => {
    const mine = ++seq.current;
    setLoading(true);
    try {
      const next = await listTasksPage(buildTaskQuery({ origin, status }, offset, TASK_PAGE_SIZE));
      if (mine !== seq.current) return; // 迟到响应（筛选已变）不覆盖新结果
      setPage({ ...next, tasks: dedupeTasks(next.tasks) });
    } catch {
      /* sidecar 未起/断线——保留上次数据，不误显空态 */
    } finally {
      if (mine === seq.current) setLoading(false);
    }
  }, [origin, status, offset]);

  useEffect(() => {
    void refresh();
    const id = setInterval(refresh, 2000);
    return () => clearInterval(id);
  }, [refresh]);

  const tasks = page?.tasks ?? null;
  const inList = !!target && !!tasks?.some(task => task.id === target);
  const external = !!tasks && !!target && selected === target && !inList;
  useEffect(() => {
    if (!target) return;
    const reveal = () => {
      setSelected(target);
      setVisit(n => n + 1);
    };
    window.addEventListener("ginno:refocus-task", reveal);
    return () => window.removeEventListener("ginno:refocus-task", reveal);
  }, [target]);

  // Never page through a large history or replace the user's filters. Reuse
  // TaskRow for the addressed task until it appears in the normal list.
  useEffect(() => {
    if (!external || !target) { setOutside(undefined); return; }
    let gone = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      try {
        const task = await getTask(target);
        if (gone) return;
        if (task.id !== target) { setOutside(null); return; }
        setOutside(task);
        if (task.status === "running") timer = setTimeout(load, 2000);
      } catch { if (!gone) setOutside(null); }
    };
    void load();
    return () => { gone = true; clearTimeout(timer); };
  }, [target, external, visit]);

  useEffect(() => {
    if (!target || selected !== target || revealed.current === visit) return;
    const button = center.current?.querySelector<HTMLButtonElement>(
      `[data-task-id="${CSS.escape(target)}"] button[aria-expanded="true"]`,
    );
    if (!button) return;
    revealed.current = visit;
    button.focus({ preventScroll: true });
    button.scrollIntoView({ block: "center" });
  }, [target, selected, visit, inList, outside]);

  const { running, recent } = groupTasks(tasks ?? []);
  const filters = { origin, status };
  const filtered = hasAnyFilter(filters);
  const facets = page?.origins ?? [];
  const total = page?.total ?? 0;
  const allTotal = page?.all_total ?? 0;
  const runningTotal = page?.running_total ?? 0;
  const shown = tasks?.length ?? 0;
  const hasPrev = offset > 0;
  const hasNext = offset + TASK_PAGE_SIZE < total;
  const pageRange = hasPrev || hasNext
    ? tr("showing", { from: offset + 1, to: offset + shown, total })
    : null;

  const clickFacet = (f: TaskOriginFacet) => {
    setOffset(0);
    setOrigin((cur) => toggleOriginFilter(cur, facetFilter(f)));
  };
  const clickRowOrigin = (t: TaskRecord) => {
    setOffset(0);
    setOrigin((cur) => toggleOriginFilter(cur, taskOriginFilter(t)));
  };

  const clearFilters = () => { setOffset(0); setOrigin(null); setStatus(null); };

  return (
    <div ref={center} className="mx-auto max-w-3xl px-6 py-8" data-testid="task-center">
      <div className="mb-4 flex flex-wrap items-center gap-2">
        <TerminalSquare className="h-5 w-5 shrink-0 text-violet" />
        <h1 className="text-lg font-semibold text-txt">{tr("title")}</h1>
        {/* 全局运行数（与侧栏徽标同口径）与列表结果数分开标注 */}
        <span
          data-testid="task-global-running"
          title={tr("globalRunning", { n: runningTotal })}
          className="rounded-full border border-line bg-card px-2 py-0.5 text-[11px] text-muted"
        >
          {tr("globalRunning", { n: runningTotal })}
        </span>
        {tasks ? (
          <span
            data-testid="task-result-count"
            className={`rounded-full border border-line bg-card px-2 py-0.5 text-[11px] text-muted ${filtered ? "border-violet text-txt" : ""}`}
            aria-live="polite"
          >
            {filtered
              ? tr("showingFiltered", { shown: total, total: allTotal })
              : pageRange ?? `${running.length} / ${total}`}
          </span>
        ) : null}
        <button
          onClick={() => void refresh()}
          className="ml-auto rounded-md p-1.5 text-faint hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
          title={tr("refresh")} aria-label={tr("refresh")}
        >
          <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />
        </button>
      </div>

      {/* 筛选条：发起人分面 + 状态条件 + 显式清除；flex-wrap 窄屏换行，不裁切 */}
      {tasks && (facets.length > 0 || filtered) && (
        <div
          className="mb-3 flex flex-wrap items-center gap-2 rounded-xl border border-line bg-card px-3 py-2"
          role="group"
          aria-label={tr("filterBar")}
          data-testid="task-filter-bar"
        >
          <span className="text-[11px] font-semibold uppercase tracking-wider text-muted">{tr("originLabel")}</span>
          {facets.map((f) => {
            const label = originLabel(f, trLoose);
            return (
              <TaskOriginFacetChip
                key={`${f.filter}:${f.filter_id}`}
                name={f.filter === "team" && f.team_name ? f.team_name : label.name}
                total={f.total}
                active={isFacetActive(f, filters)}
                onClick={() => clickFacet(f)}
                title={label.full}
              />
            );
          })}
          <span className="mx-1 h-4 w-px bg-line" aria-hidden="true" />
          {(["running", "done"] as const).map((s) => (
            <button
              key={s}
              type="button"
              data-testid={`task-status-${s}`}
              aria-pressed={status === s}
              onClick={() => { setOffset(0); setStatus((cur) => (cur === s ? null : s)); }}
              className={`rounded-full border px-2.5 py-1 text-[12px] transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet ${
                status === s ? "border-violet bg-violet/15 text-txt" : "border-line bg-card text-muted hover:border-violet hover:text-txt"
              }`}
            >
              {s === "running" ? tr("statusRunning") : tr("statusDone")}
              {s === "running" && !origin ? (
                <span className="ml-1.5 rounded-full bg-base px-1.5 font-mono text-[10.5px] tabular-nums text-muted">{facetCountLabel(runningTotal) || "0"}</span>
              ) : null}
            </button>
          ))}
          {filtered && (
            <button
              type="button"
              data-testid="task-origin-clear"
              onClick={clearFilters}
              className="ml-auto inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:border-violet hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
              title={tr("clearFilters")}
            >
              <X className="h-3 w-3" /> {tr("clearFilters")}
            </button>
          )}
        </div>
      )}

      {external && (outside ? (
        <TaskRow key={outside.id} task={outside} selected tr={trLoose}
          onSelect={() => setSelected(null)} originActive={isTaskOriginActive(outside, filters)}
          onOriginClick={() => clickRowOrigin(outside)} />
      ) : outside === null ? (
        <div role="status" className="mb-3 flex flex-wrap items-center gap-2 text-body text-muted">
          {tr("targetUnavailable")}
          <button className="ui-action" onClick={() => { setOutside(undefined); setVisit(n => n + 1); }}>{tr("refresh")}</button>
        </div>
      ) : <p role="status" className="text-body text-muted">{tr("loading")}</p>)}

      {!tasks ? (
        <div className="flex items-center gap-2 py-16 text-sm text-faint" role="status">
          <Loader2 className="h-4 w-4 animate-spin" /> {tr("loading")}
        </div>
      ) : tasks.length === 0 ? (
        <div className="py-16 text-center text-sm text-faint" role="status" data-testid={filtered ? "task-empty-filtered" : "task-empty"}>
          {filtered ? tr("emptyFiltered") : tr("empty")}
          {filtered ? (
            <button
              type="button"
              onClick={clearFilters}
              className="ml-2 rounded-md border border-line2 px-2 py-1 text-[12px] text-muted hover:border-violet hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
            >
              {tr("clearFilters")}
            </button>
          ) : null}
        </div>
      ) : (
        <div aria-busy={loading} data-testid="task-list">
          {running.length > 0 && (
            <>
              <div className="px-1 pb-1.5 pt-2 text-[11px] font-semibold uppercase tracking-wider text-muted">
                {tr("runningGroup")} · {running.length}
              </div>
              {running.map((t) => (
                <TaskRow
                  key={t.id}
                  task={t}
                  tr={trLoose}
                  selected={selected === t.id}
                  onSelect={() => setSelected(selected === t.id ? null : t.id)}
                  originActive={isTaskOriginActive(t, filters)}
                  onOriginClick={() => clickRowOrigin(t)}
                />
              ))}
            </>
          )}
          {recent.length > 0 && (
            <>
              <div className="px-1 pb-1.5 pt-4 text-[11px] font-semibold uppercase tracking-wider text-muted">{tr("recentGroup")}</div>
              {recent.map((t) => (
                <TaskRow
                  key={t.id}
                  task={t}
                  tr={trLoose}
                  selected={selected === t.id}
                  onSelect={() => setSelected(selected === t.id ? null : t.id)}
                  originActive={isTaskOriginActive(t, filters)}
                  onOriginClick={() => clickRowOrigin(t)}
                />
              ))}
            </>
          )}
        </div>
      )}

      {/* 分页区：与筛选栏数量同步；跨页时可见 */}
      {pageRange !== null && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-[12px] text-muted" data-testid="task-pagination">
          <span aria-live="polite">{pageRange}</span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              data-testid="task-page-prev"
              disabled={!hasPrev}
              onClick={() => setOffset(Math.max(0, offset - TASK_PAGE_SIZE))}
              className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 hover:border-violet hover:text-txt disabled:cursor-not-allowed disabled:opacity-40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
            >
              <ChevronLeft className="h-3.5 w-3.5" /> {tr("pagePrev")}
            </button>
            <button
              type="button"
              data-testid="task-page-next"
              disabled={!hasNext}
              onClick={() => setOffset(offset + TASK_PAGE_SIZE)}
              className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 hover:border-violet hover:text-txt disabled:cursor-not-allowed disabled:opacity-40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
            >
              {tr("pageNext")} <ChevronRight className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
