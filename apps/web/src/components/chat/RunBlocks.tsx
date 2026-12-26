"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { AlertTriangle, Check, Circle, Loader2, MessageSquare, Pause, RotateCcw, SkipForward, Square, Trash2, Workflow, Wrench } from "lucide-react";
import type { WorkflowRun } from "@/lib/types";
import { useGinno } from "@/lib/store";
import { useTranslations } from "next-intl";
import { RunErrorBox } from "@/components/workflow/RunErrorBox";
import { HumanInputCard } from "@/components/workflow/HumanInputCard";

/** chat 域翻译 + 动态 key 收敛转型（本文件共用；理由见 blocks.tsx useChatT）。 */
function useChatT() {
  const tc = useTranslations("chat");
  const tr = tc as unknown as {
    (key: string, values?: Record<string, string | number>): string;
    has(key: string): boolean;
  };
  return { tc, tr };
}

/** run 状态枚举的展示标签：chat.status.* 命中即译，未识别的状态回退原值
 *  （STATUS_LABEL 导出形状不变——workflow 页面等外部使用方仍读它）。
 *  侧栏运行行 / workflow / studio 的状态标签统一走本 hook 做 key 渲染。 */
export function useRunStatusLabel() {
  const { tr } = useChatT();
  return (status?: string) => {
    const key = `status.${status ?? ""}`;
    if (tr.has(key)) return tr(key);
    return (status && STATUS_LABEL[status]) || status || "";
  };
}

export const STATUS_COLOR: Record<string, string> = {
  done: "#22c55e",
  ok: "#22c55e",
  running: "#3b82f6",
  paused: "#f59e0b",
  pending: "#71717a",
  failed: "#ef4444",
  cancelled: "#71717a",
  interrupted: "#f97316",
  skipped: "#a1a1aa",
};

export const STATUS_LABEL: Record<string, string> = {
  done: "Completed",
  ok: "Completed",
  running: "Running",
  paused: "Paused",
  pending: "Pending",
  failed: "Failed",
  cancelled: "Cancelled",
  interrupted: "Interrupted",
  skipped: "Skipped",
};

/** Run 级状态 meta（运行子会话视图顶栏用；色值与上方 STATUS_COLOR 同源）。
 *  语义对齐 blocks.tsx 的 SUBAGENT_STATUS_META（emoji 契约 + 中文标签）。 */
export const RUN_STATUS_META: Record<
  string,
  { emoji: string; label: string; color: string }
> = {
  running: { emoji: "🟢", label: "Running", color: STATUS_COLOR.running },
  paused: { emoji: "⏳", label: "Paused", color: STATUS_COLOR.paused },
  done: { emoji: "✅", label: "Completed", color: STATUS_COLOR.done },
  failed: { emoji: "⚠️", label: "Failed", color: STATUS_COLOR.failed },
  cancelled: { emoji: "⛔", label: "Cancelled", color: STATUS_COLOR.cancelled },
  interrupted: { emoji: "⚠️", label: "Interrupted", color: STATUS_COLOR.interrupted },
};

function Glyph({ status }: { status?: string }) {
  const c = STATUS_COLOR[status || "pending"] || STATUS_COLOR.pending;
  if (status === "done" || status === "ok") return <Check className="h-3.5 w-3.5" style={{ color: c }} />;
  if (status === "running") return <Loader2 className="h-3.5 w-3.5 animate-spin" style={{ color: c }} />;
  if (status === "skipped") return <SkipForward className="h-3.5 w-3.5" style={{ color: c }} />;
  return <Circle className="h-3.5 w-3.5" style={{ color: c }} />;
}

export function fmtElapsed(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

// Paused-at-human-step glyph (workflow-ux-redesign P1): a waiting step is not
// "spinning work" — it's waiting for YOU. Yellow speech bubble; finite pulse
// (2026-11-15 空闲治理：等人态可能常驻数小时，infinite 会逐帧驱动渲染)。
function HumanWaitGlyph() {
  return <MessageSquare className="h-3.5 w-3.5 animate-pulse-finite text-yellow" />;
}

const TERMINAL = new Set(["done", "failed", "cancelled", "interrupted"]);
const RETRYABLE = new Set(["failed", "cancelled", "interrupted"]);
const STUCK_FALLBACK_S = 120; // no history yet → 2 min (was a fixed 5 min)

/**
 * In-chat live run block (design A): renders a workflow run bound to this session,
 * driven by run.event/run.status push events. Shows live step states + controls
 * (pause/cancel while running, continue when paused, retry/delete when terminal)
 * + a link to the workflow page. Shared by the right-panel Workflow tab.
 */
export function LiveRunBlock({
  tickEnabled = true,
  run,
  onCancel,
  onPause,
  onContinue,
  onRetry,
  onDelete,
  onRetryFromCheckpoint,
}: {
  tickEnabled?: boolean;
  run: WorkflowRun;
  onCancel?: (runId: string) => void;
  onPause?: (runId: string) => void;
  onContinue?: (runId: string) => void;
  onRetry?: (runId: string) => void | Promise<{ ok?: boolean; detail?: string } | void>;
  onDelete?: (runId: string) => void;
  onRetryFromCheckpoint?: (runId: string) => Promise<{ ok?: boolean; detail?: string } | void>;
}) {
  const router = useRouter();
  const g = useGinno();
  const { tc } = useChatT();
  const statusLabel = useRunStatusLabel();
  const done = run.steps.filter((s) => s.status === "done").length;
  const total = run.steps.length;
  const c = STATUS_COLOR[run.status] || STATUS_COLOR.pending;
  const label = statusLabel(run.status);
  const isTerminal = TERMINAL.has(run.status);
  const showFailure = run.status === "failed" || run.status === "interrupted" || run.status === "cancelled";
  // Paused because a human node asked a question → answer card (P1). Other
  // paused reasons (manual pause / supervisor) keep the generic 继续 button.
  const humanInterrupt =
    run.status === "paused" && run.pending_interrupt?.kind === "human"
      ? run.pending_interrupt
      : null;
  // Manual pause (workflow-ux-redesign #14): user-suspended mid-run; generic
  // 继续/取消 controls, no answer card, no dock badge.
  const manualPaused = run.status === "paused" && run.pending_interrupt?.kind === "manual";
  // Live in-flight tool call for the current step (P1 visibility).
  const activity = run.status === "running" ? g.liveToolActivity[run.id] : undefined;

  // Entrance reaction (work item D): runs born after this component mounted
  // (UI trigger / agent run.bind / retry product) slide in + pulse twice.
  // Historical rows loaded on first paint stay quiet.
  const mountedAt = useRef(Date.now());
  const isNew = run.started * 1000 > mountedAt.current - 2000;

  // Retry reaction: busy spinner, then either the "已重试" hand-off (data
  // refresh stamps retry_run_id) or a shake + inline reason.
  const [retryBusy, setRetryBusy] = useState(false);
  const [retryErr, setRetryErr] = useState<string | null>(null);
  const handleRetry = async () => {
    if (!onRetry) return;
    setRetryBusy(true);
    setRetryErr(null);
    try {
      const r = await onRetry(run.id);
      if (r && r.ok === false) {
        setRetryErr(r.detail || tc("run.retryFailed"));
        setRetryBusy(false);
      }
      // ok (or void): stay busy — the refresh replaces this button with 已重试
      // and the new run card animates in below/above.
    } catch {
      setRetryErr(tc("run.retryFailedNoConn"));
      setRetryBusy(false);
    }
  };

  // Re-render once a second while the run is active so elapsed/stuck stay live.
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!tickEnabled || isTerminal) return;
    const t = setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [isTerminal, tickEnabled]);
  const now = Date.now() / 1000;
  const elapsed = run.status === "running" ? now - run.started : null;
  // P3 adaptive stuck: 3× the workflow's average completed duration (min 60s);
  // falls back to 2 min when there is no history yet.
  const hist = g.runDurationByWorkflow[run.workflow_id] || [];
  const avgDone = hist.length ? hist.reduce((a, b) => a + b, 0) / hist.length : null;
  const stuckAfter = avgDone ? Math.max(60, avgDone * 3) : STUCK_FALLBACK_S;
  const stuck = run.status === "running" && now - run.updated > stuckAfter;

  return (
    <div
      {...(humanInterrupt ? { "data-waiting-human": "true" } : {})}
      className={`my-2 rounded-lg border border-violet/40 bg-violet/[0.06] p-3 ${
        isNew ? "anim-slide-in anim-pulse-ring" : ""
      }`}
    >
      <div
        onClick={() => {
          // Deep-link to THIS run in the Studio observer (design B): without
          // the hash the Studio falls back to its first recipe — a run of
          // workflow X must open X's run view, not whatever is first.
          // The hash rides in sessionStorage too: Next App Router commits the
          // URL AFTER mounting the target page, so reading location.hash on
          // mount races (observed: the correct push was then overwritten by
          // the first-recipe fallback — the「每次都跳到 rewrite」bug).
          const h = `#wf=${run.workflow_id}&tab=run&run=${run.id}`;
          try {
            sessionStorage.setItem("ginno:studio-deeplink", h);
          } catch {
            /* private mode etc. — hash fallback still applies */
          }
          router.push(`/workflows${h}`);
        }}
        title={tc("workflow.openDetails")}
        className="mb-2 flex cursor-pointer items-center gap-1.5 text-sm font-medium text-txt hover:text-violet"
      >
        {humanInterrupt ? <MessageSquare className="h-3.5 w-3.5 text-yellow" /> : <Workflow className="h-3.5 w-3.5 text-violet" />}
        {run.name || tc("workflow.fallbackName")}
        {/* 运行子会话视图入口（run view 方案）：卡片本体仍是 Studio deep-link
            （行为不变），这个独立小按钮原地打开全屏运行视图——已在 "/" 时
            （聊天页/右侧 Workflow 面板）不换路由，其它页面先切回去。 */}
        <button
          onClick={(e) => {
            e.stopPropagation(); // 别触发整行的 Studio deep-link
            g.openRunView(run.id);
            if (window.location.pathname !== "/") router.push("/");
          }}
          title={tc("run.openViewTitle")}
          className="ml-1 shrink-0 rounded border border-line2 px-1 py-px text-[10px] font-normal text-faint transition-colors hover:border-violet/50 hover:text-violet"
        >
          {tc("run.viewRun")}
        </button>
        <span className="ml-auto flex items-center gap-1.5 text-xs font-normal" style={{ color: c }}>
          {elapsed !== null && <span className="text-faint">⏱ {fmtElapsed(elapsed)}</span>}
          {stuck && (
            <span
              className="flex items-center gap-0.5 rounded-full bg-yellow/15 px-1.5 py-0.5 text-[10px] text-yellow"
              title={
                avgDone
                  ? tc("run.stuckTitleAvg", { avg: fmtElapsed(avgDone), elapsed: fmtElapsed(now - run.started) })
                  : tc("run.stuckTitle")
              }
            >
              <AlertTriangle className="h-3 w-3" /> {tc("run.possiblyStuck")}
            </span>
          )}
          <span className="inline-block h-2 w-2 rounded-full" style={{ background: c }} />
          {label} · {done}/{total}
          {/* stability plan P2: soft failures (on_error=continue) finish the run
              "done" but must stay visible — amber count next to the status. */}
          {isTerminal && (run.warnings ?? 0) > 0 && (
            <span
              className="ml-1 text-yellow"
              title={tc("run.warningsTitle")}
            >
              ⚠ {run.warnings}
            </span>
          )}
        </span>
      </div>
      <div className="space-y-1">
        {run.steps.map((s) => {
          // The step a paused human node is waiting on (P1): speech-bubble
          // glyph instead of the running spinner.
          const waitingHuman = !!humanInterrupt && humanInterrupt.node_id === s.id;
          return (
            <div key={s.id}>
              <div className="flex items-center gap-2 text-xs">
                {waitingHuman ? <HumanWaitGlyph /> : <Glyph status={s.status} />}
                <span className={s.status === "done" ? "text-muted line-through" : "text-txt"}>{s.title}</span>
                {s.cached && (
                  // 跨 run 结果缓存命中（odw-comparison P1-①）：重放上次结果，
                  // 无模型调用。来自 run JSON step 行的持久标记。
                  <span className="text-[10px] text-faint" title={tc("run.reusedTitle")}>
                    ↻ {tc("run.reused")}
                  </span>
                )}
              </div>
              {/* live tool call under the running step (P1): latest in-flight
                  call only; cleared when its tool_result lands. */}
              {activity && activity.nodeId === s.id && s.status === "running" && (
                <div className="ml-5 flex items-center gap-1.5 text-[11px] text-faint">
                  <Wrench className="h-3 w-3 shrink-0" />
                  <span className="font-mono text-muted">{activity.toolName}</span>
                  {activity.argsPreview && <span className="truncate">· {activity.argsPreview}</span>}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {showFailure && (
        <RunErrorBox
          run={run}
          onRetryFromCheckpoint={onRetryFromCheckpoint ? () => onRetryFromCheckpoint(run.id) : undefined}
        />
      )}

      {/* Human answer card (P1): replaces the generic 继续 button when the run
          is paused at a human node with a question to answer. */}
      {humanInterrupt && (
        <HumanInputCard
          runId={run.id}
          question={(humanInterrupt.question as string | undefined) ?? null}
          nodeTitle={run.steps.find((s) => s.id === humanInterrupt.node_id)?.title}
        />
      )}

      {(run.status === "running" || (run.status === "paused" && !humanInterrupt)) && (
        <div className="mt-2 flex gap-2">
          {run.status === "running" && onPause && (
            <button
              onClick={() => onPause(run.id)}
              title={tc("run.pauseTitle")}
              className="btn-press flex items-center gap-1 rounded-md border border-yellow/40 px-2 py-1 text-xs text-yellow hover:bg-yellow/10"
            >
              <Pause className="h-3 w-3" /> {tc("run.pause")}
            </button>
          )}
          {run.status === "running" && onCancel && (
            <button
              onClick={() => onCancel(run.id)}
              className="btn-press flex items-center gap-1 rounded-md border border-red/40 px-2 py-1 text-xs text-red hover:bg-red/10"
            >
              <Square className="h-3 w-3" /> {tc("run.cancel")}
            </button>
          )}
          {run.status === "paused" && onContinue && (
            <button
              onClick={() => onContinue(run.id)}
              className="btn-press flex items-center gap-1 rounded-md border border-yellow/40 px-2 py-1 text-xs text-yellow hover:bg-yellow/10"
            >
              <Check className="h-3 w-3" /> {manualPaused ? tc("run.resume") : tc("run.continue")}
            </button>
          )}
          {run.status === "paused" && onCancel && (
            <button
              onClick={() => onCancel(run.id)}
              className="btn-press flex items-center gap-1 rounded-md border border-red/40 px-2 py-1 text-xs text-red hover:bg-red/10"
            >
              <Square className="h-3 w-3" /> {tc("run.cancel")}
            </button>
          )}
        </div>
      )}

      {isTerminal && RETRYABLE.has(run.status) && (onRetry || onDelete) && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {onRetry &&
            (run.retry_run_id ? (
              <span className="flex items-center gap-1 text-[11px] text-faint">{tc("run.retried")}</span>
            ) : (
              <button
                onClick={handleRetry}
                disabled={retryBusy}
                className={`btn-press flex items-center gap-1 rounded-md border border-violet/40 px-2 py-1 text-xs text-violet hover:bg-violet/10 disabled:opacity-50 ${
                  retryErr ? "anim-shake" : ""
                }`}
              >
                {retryBusy ? (
                  <Loader2 className="h-3 w-3 animate-spin" />
                ) : (
                  <RotateCcw className="h-3 w-3" />
                )}
                {retryBusy ? tc("run.retrying") : tc("run.retry")}
              </button>
            ))}
          {onDelete && (
            <button
              onClick={() => onDelete(run.id)}
              className="btn-press flex items-center gap-1 rounded-md border border-line px-2 py-1 text-xs text-muted hover:bg-red/10 hover:text-red"
            >
              <Trash2 className="h-3 w-3" /> {tc("run.delete")}
            </button>
          )}
          {retryErr && <span className="selectable text-[11px] text-red">{retryErr}</span>}
        </div>
      )}
    </div>
  );
}
