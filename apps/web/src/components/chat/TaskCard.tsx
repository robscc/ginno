"use client";

/**
 * 聊天内常驻后台任务卡（background-tasks-design.md §6.1，评审决策 4：一个
 * task_id 整条时间线只有这一张卡）。由 toolBlocks 的 bg_run 特判渲染：
 * 工具气泡不再返回，而是这张卡接管到终态之后（不随 tool.end 折叠）。
 *
 * 状态不来自 turn 事件而来自 /api/tasks 轮询：任务的生命周期横跨多个 turn
 * （甚至跨 app 重启——interrupted 卡在重启后仍要显示），流式 block 只负责
 * 把 taskId 带进来。running 时 2s 轮询 + 1s 计时；终态一次拉齐后停表。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { CheckCircle2, ChevronRight, CircleAlert, Loader2, Square, TerminalSquare, Trash2 } from "lucide-react";
import {
  getTask,
  removeTask,
  stopTask,
  taskLogs,
  TASK_TERMINAL,
  type TaskRecord,
} from "@/lib/runtime";
import type { Block } from "./blocks/types";
import { useChatT } from "./blocks/i18n";
import { CommandPreview } from "./CommandPreview";

/** bg_run 结果文本的机器头：``task=t_xxxxxxxx status=running pid=123``。 */
export function parseBgTaskId(content: string): string | null {
  const m = /\btask=(t_[0-9a-f]+)/.exec(content || "");
  return m ? m[1] : null;
}

function fmtElapsed(startedAt: number | null | undefined, now = Date.now() / 1000): string {
  if (!startedAt) return "";
  const s = Math.max(0, Math.floor(now - startedAt));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${String(sec).padStart(2, "0")}s`;
  return `${sec}s`;
}

function badgeOf(
  t: TaskRecord | null,
  tc: ReturnType<typeof useChatT>["tc"],
): { text: string; color: string; bg: string; spin?: boolean } {
  if (!t) return { text: "…", color: "var(--st-skipped)", bg: "transparent" };
  switch (t.status) {
    case "running":
      if (t.cancel_requested) return { text: tc("taskCard.badge.cancelRequested"), color: "var(--st-missed)", bg: "rgb(var(--card2))" };
      return t.watch_muted
        ? { text: tc("taskCard.badge.muted"), color: "var(--st-missed)", bg: "color-mix(in srgb, var(--st-missed) 12%, transparent)" }
        : { text: tc("taskCard.badge.running"), color: "var(--st-running)", bg: "color-mix(in srgb, var(--st-running) 12%, transparent)", spin: true };
    case "finished":
      return t.exit_code === 0
        ? { text: t.source === "mcp" ? tc("taskCard.badge.completed") : `EXIT 0`, color: "var(--st-ok)", bg: "color-mix(in srgb, var(--st-ok) 12%, transparent)" }
        : { text: t.source === "mcp" ? tc("taskCard.badge.failed") : `EXIT ${t.exit_code ?? "?"}`, color: "var(--st-error)", bg: "color-mix(in srgb, var(--st-error) 12%, transparent)" };
    case "stopped":
      return { text: tc("taskCard.badge.stopped"), color: "var(--st-skipped)", bg: "rgb(var(--card2))" };
    case "timeout":
      return { text: tc("taskCard.badge.timeout"), color: "var(--st-missed)", bg: "color-mix(in srgb, var(--st-missed) 12%, transparent)" };
    case "interrupted":
      return { text: tc("taskCard.badge.interrupted"), color: "var(--st-missed)", bg: "color-mix(in srgb, var(--st-missed) 12%, transparent)" };
    default:
      return { text: tc("taskCard.badge.failedToStart"), color: "var(--st-error)", bg: "color-mix(in srgb, var(--st-error) 12%, transparent)" };
  }
}

export function TaskCard({ taskId }: { taskId: string }) {
  const { tc } = useChatT();
  const [task, setTask] = useState<TaskRecord | null>(null);
  const [tail, setTail] = useState<string[]>([]);
  const [open, setOpen] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [removed, setRemoved] = useState(false);
  const [tick, setTick] = useState(0);
  const alive = useRef(true);
  const taskRef = useRef<TaskRecord | null>(null);
  useEffect(() => { taskRef.current = task; }, [task]);

  const refresh = useCallback(async () => {
    try {
      const t = await getTask(taskId);
      // json() 对 404 只解析不抛错——{ok:false} 形状必须显式识别：
      // 任务已在别处删除（或旧 sidecar 无记录）→ 定格为 removed，
      // 绝不能让 undefined 流进 setTail/setTask 崩掉整页。
      if (!t || (t as { ok?: boolean }).ok === false) {
        if (alive.current) setRemoved(true);
        return;
      }
      const logs = await taskLogs(taskId, { tail: 6 });
      if (!alive.current) return;
      setTask(t);
      setTail(Array.isArray(logs?.lines) ? logs.lines : []);
    } catch {
      /* 网络类失败：保留最后已知状态 */
    }
  }, [taskId]);

  // 单 interval：1s 计时；running 时每 2s 拉状态+尾部。终态后停表
  // （2026-11-15 空闲治理：旧版终态仍 1s tick，历史卡每张每秒重渲染；
  // elapsed 已由 dur 固化，展开区/按钮无需秒级即时性）。
  useEffect(() => {
    alive.current = true;
    void refresh();
    let laps = 0;
    const id = setInterval(() => {
      const t = taskRef.current;
      if (t && TASK_TERMINAL.has(t.status)) {
        clearInterval(id);
        return;
      }
      laps += 1;
      setTick(laps);
      if (t && laps % 2 === 0) void refresh();
    }, 1000);
    return () => {
      alive.current = false;
      clearInterval(id);
    };
  }, [refresh]);

  if (removed) {
    return (
      <div className="my-1.5 rounded-lg border border-line bg-card px-3 py-2 text-xs text-faint">
        {tc("taskCard.removed")}
      </div>
    );
  }

  const b = badgeOf(task, tc);
  const running = !!task && !TASK_TERMINAL.has(task.status);
  const elapsed = task?.dur || (task?.started_at ? fmtElapsed(task.started_at) : "");
  const expanded = open ?? !running;

  const onAction = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try { await fn(); } catch { /* surfaced by next poll */ }
    setBusy(false);
    await refresh();
  };

  return (
    <div className="my-1.5 overflow-hidden rounded-lg border border-line bg-card"
      style={running ? { borderColor: "color-mix(in srgb, var(--st-running) 35%, rgb(var(--line)))" } : undefined}
      data-testid={`bg-task-${taskId}`}
    >
      <div className="flex items-center gap-2.5 px-3 py-2">
        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-card2"
          style={{ color: b.color }}>
          <TerminalSquare className="h-3.5 w-3.5" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-[13px] font-semibold">{task?.title || taskId}</span>
            <span className="inline-flex shrink-0 items-center gap-1.5 rounded px-1.5 py-0.5 text-[10px] font-bold tracking-wide"
              style={{ color: b.color, background: b.bg }}>
              {b.spin && <Loader2 className="h-2.5 w-2.5 animate-spin" style={{ color: b.color }} />}
              {b.text}
            </span>
          </div>
          {task?.progress && <div className="truncate text-[11px] text-muted" title={task.progress}>{task.progress}</div>}
          {task?.command && (
            <CommandPreview command={task.command} cwd={task.cwd} testId="bg-task-cmd-collapsed"
              className="mt-0.5 block w-full truncate rounded-sm text-left font-mono text-[11px] text-muted hover:text-txt">
              $ {task.command}
            </CommandPreview>
          )}
        </div>
        <span className="shrink-0 font-mono text-[11px] tabular-nums text-faint" key={tick}>
          {elapsed}
        </span>
        <div className="flex shrink-0 gap-1.5">
          {running ? (
            <button
              disabled={busy || task?.cancel_requested}
              onClick={() => onAction(() => stopTask(taskId))}
              className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:border-rose-500 hover:text-rose-400 disabled:opacity-50"
            >
              <Square className="h-3 w-3" /> {tc("taskCard.stop")}
            </button>
          ) : (
            <button
              disabled={busy}
              onClick={() => { setRemoved(true); void removeTask(taskId); }}
              className="inline-flex items-center gap-1 rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:border-rose-500 hover:text-rose-400 disabled:opacity-50"
            >
              <Trash2 className="h-3 w-3" /> {tc("taskCard.remove")}
            </button>
          )}
        </div>
      </div>
      <div className="truncate px-3 pb-1.5 font-mono text-[10.5px] text-faint">
        ~/.ginno/tasks/{taskId}/output.log
        {running && task?.pid ? ` · pid ${task.pid}` : ""}
        {task?.truncated ? ` · ${tc("taskCard.truncated")}` : ""}
        {task?.detached ? " · detached" : ""}
        {!running && task?.status !== "interrupted" && task?.notify !== false ? ` · ${tc("taskCard.injected")}` : ""}
        {task?.status === "interrupted" ? ` · ${tc("taskCard.interruptedNote")}` : ""}
      </div>
      <details open={expanded} className="border-t border-line bg-base/40">
        <summary
          className="cursor-pointer select-none px-3 py-1.5 text-[11px] text-faint hover:text-muted"
          onClick={(e) => { e.preventDefault(); setOpen(!expanded); }}
        >
          ⌄ {tc("taskCard.outputTail")} ({tail.length})
        </summary>
        <pre className="max-h-36 overflow-y-auto whitespace-pre-wrap break-all px-3 pb-2.5 font-mono text-[11px] leading-relaxed text-muted">
          {tail.join("\n") || tc("taskCard.noOutput")}
        </pre>
      </details>
    </div>
  );
}

// Command previews are fetched on demand, independently of the run card.
const taskCmdCache = new Map<string, Promise<TaskRecord | null>>();
const REAL_TID_RE = /^t_[0-9a-zA-Z_-]+$/;

function fetchTaskOnce(tid: string): Promise<TaskRecord | null> {
  let p = taskCmdCache.get(tid);
  if (!p) {
    p = getTask(tid).catch(() => null);
    taskCmdCache.set(tid, p);
  }
  return p;
}

type TaskEvent = Extract<Block, { kind: "task_event" }>;

export function isTaskReceipt(block: Block): block is TaskEvent {
  return block.kind === "task_event" && block.ev !== "lastwords";
}

export function TaskEventBubbles({ blocks }: { blocks: TaskEvent[] }) {
  return (
    <div className="flex w-full min-w-0 flex-col items-end gap-2">
      {blocks.map((block, index) => (
        <div key={`${block.taskId}-${index}`} data-block-idx={index} className="w-full min-w-0 max-w-2xl">
          <TaskEventBand block={block} />
        </div>
      ))}
    </div>
  );
}

function TaskOutput({ block }: { block: TaskEvent }) {
  const { tc } = useChatT();
  const [tail, setTail] = useState<string | null>();
  const pending = useRef(false);
  if (!block.log && !REAL_TID_RE.test(block.taskId)) return null;
  return (
    <details className="group/output min-w-0 text-xs text-muted"
      onToggle={async event => {
        if (!event.currentTarget.open || block.log || tail != null || pending.current) return;
        pending.current = true;
        setTail(undefined);
        try {
          const result = await taskLogs(block.taskId, { tail: 40 });
          setTail(Array.isArray(result?.lines) ? result.lines.join("\n") : null);
        } catch { setTail(null); }
        finally { pending.current = false; }
      }}>
      <summary title={tc("taskCard.outputTail")} aria-label={tc("taskCard.outputTail")}
        className="absolute right-1 top-1.5 flex size-8 cursor-pointer list-none items-center justify-center rounded-md hover:bg-card focus-visible:ring-2 focus-visible:ring-violet [@media(pointer:coarse)]:top-0 [@media(pointer:coarse)]:size-[44px] [&::-webkit-details-marker]:hidden">
        <ChevronRight aria-hidden className="size-4 rotate-90 group-open/output:-rotate-90" />
      </summary>
      <pre className="selectable mx-3 mb-2 max-h-48 overflow-auto overscroll-contain whitespace-pre-wrap break-words rounded-md bg-card p-2 text-xs text-txt">
        {block.log || (tail === undefined ? tc("taskCard.loadingTail") : tail === null ? tc("taskCard.missingTail") : tail || tc("taskCard.noOutput"))}
      </pre>
    </details>
  );
}

export function TaskEventBand({ block, embedded = false }: { block: TaskEvent; embedded?: boolean }) {
  const { tc } = useChatT();
  const [loaded, setLoaded] = useState<{ id: string; task: TaskRecord } | null>(null);
  const task = loaded?.id === block.taskId ? loaded.task : null;
  const label =
    block.ev === "healthy" ? tc("taskCard.evHealthy")
    : block.ev === "watch" ? tc("taskCard.evWatch")
    : block.ev === "finished" ? tc(block.exit === 0 ? "taskCard.badge.completed" : block.exit == null ? "taskCard.evFinished" : "taskCard.badge.failed", { exit: "?" })
    : block.ev === "stopped" ? tc("taskCard.evStopped")
    : block.ev === "timeout" ? tc("taskCard.evTimeout")
    : block.ev === "failed_to_start" ? tc("taskCard.badge.failedToStart")
    : block.ev === "interrupted" ? tc("taskCard.badge.interrupted")
    : block.ev === "watch_muted" ? tc("taskCard.badge.muted")
    : block.ev === "lastwords" ? tc("taskCard.evLastwords")
    : block.ev;
  // Recovery notices belong to a separate flow. A notice without a matching
  // continuation must remain visible and must never request a task log.
  if (block.ev === "lastwords") {
    return <div className="my-1 flex min-w-0 items-center gap-1.5 border-l-2 py-0.5 pl-2 text-xs text-muted"
      style={{ borderColor: "var(--st-missed)" }}>
      <span style={{ color: "var(--st-missed)" }} aria-hidden>▸</span>
      <span className="truncate">{label} · {block.title || block.taskId}</span>
    </div>;
  }
  const failed = block.ev === "failed_to_start" || block.ev === "timeout" || block.ev === "interrupted" ||
    (block.ev === "finished" && block.exit != null && block.exit !== 0);
  const success = block.ev === "healthy" || (block.ev === "finished" && block.exit === 0);
  const Icon = failed ? CircleAlert : success ? CheckCircle2 : TerminalSquare;
  const heading = (
    <>
      <span className="task-result-state inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs font-semibold">
        <Icon aria-hidden className="size-4 shrink-0" />{label}
      </span>
      <span className="task-result-title min-w-0 flex-1 select-text whitespace-pre-wrap text-sm font-medium leading-relaxed text-txt [overflow-wrap:anywhere]">{block.title || block.taskId}</span>
      {(block.exit != null || block.dur) && <span className="task-result-meta flex shrink-0 items-center gap-2 whitespace-nowrap font-mono text-xs tabular-nums text-muted">
        {block.exit != null && <span>exit {block.exit}</span>}
        {block.exit != null && block.dur && <span aria-hidden>·</span>}
        {block.dur && <span>{block.dur}</span>}
      </span>}
    </>
  );
  const content = "task-result-line flex min-h-11 w-full min-w-0 items-center gap-3 rounded-[inherit] px-3 py-1.5 text-left";
  return (
    <div data-task-receipt={embedded ? "inline" : "bubble"} data-task-status={block.ev}
      data-tone={failed ? "error" : success ? "ok" : "neutral"}
      className={`task-result relative min-w-0 rounded-xl border ${embedded ? "my-2" : ""}`}>
      {REAL_TID_RE.test(block.taskId) ? (
        <CommandPreview key={block.taskId} command={task?.command} cwd={task?.cwd}
          className={`${content} focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-violet`}
          testId={`task-event-trigger-${block.taskId}`} panelTestId={`task-event-cmd-${block.taskId}`}
          load={() => {
            if (task) return;
            void fetchTaskOnce(block.taskId).then(value => {
              if (value?.command) setLoaded({ id: block.taskId, task: value });
            });
          }}>
          {heading}
        </CommandPreview>
      ) : <div className={content}>{heading}</div>}
      <TaskOutput key={block.taskId} block={block} />
    </div>
  );
}
