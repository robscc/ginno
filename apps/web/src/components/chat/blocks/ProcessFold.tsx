"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { AlertCircle, ChevronRight, HelpCircle, Loader2, Sparkles, X } from "lucide-react";
import { toolLabel } from "@/lib/toolLabels";
import { useChatT } from "./i18n";
import type { Block } from "./types";
import { PREVIEW_ROWS, processFileName, processPreview, processStatus, showsRunningCommand, type ProcessPreviewRow } from "./processGroups";
import { ToolRowStatus } from "./ToolRow";

export const REVEAL_PROCESS_BLOCK = "ginno:reveal-process-block";

/** 直播过程卡的一条尾行：与工具行同一套图标/字号/前缀样式，固定单行高度
 *  （h-6 = 1.5rem）。只做预览，点击整张卡打开明细弹窗。 */
function PreviewRow({ row }: { row: ProcessPreviewRow }) {
  const { tc } = useChatT();
  const label = row.kind === "tool"
    ? `${toolLabel(row.name ?? "")}${row.pending ? "…" : ""}`
    : row.kind === "thinking" || row.kind === "reasoning_summary"
      ? tc("process.reviewed")
      : row.kind === "subagent_result"
        ? tc("process.reports", { count: 1 })
        : tc("process.planUpdates", { count: 1 });
  return (
    <div data-process-preview-row=""
      className="flex h-6 min-w-0 items-center gap-1.5 px-2 font-mono text-meta text-faint">
      <ToolRowStatus state={row.state === "running" ? "running" : row.state === "failed" ? "failed" : "success"} decorative />
      <span className="min-w-0 flex-1 truncate" title={row.preview ? `${label} · ${row.preview}` : label}>
        {/* 只有真正的工具行带「工具 ·」前缀：思考摘要/回报/清单更新不是工具
            （2026-12-26 用户反馈：思考摘要显示成了「工具 · 思考摘要」）。 */}
        {row.kind === "tool" && tc("tools.prefix")}
        <span className="font-medium text-txt/80">{label}</span>
        {row.preview && <span> · {row.preview}</span>}
      </span>
    </div>
  );
}

export function ProcessFold({
  blocks, indexes, streaming, tail, offline, parked, onInspect, attention, children,
}: {
  blocks: Block[];
  indexes: number[];
  streaming: boolean;
  tail: boolean;
  offline: boolean;
  parked: boolean;
  onInspect?: () => void;
  /** Reports that must stay visible and render right below this group (failed /
   *  waiting for the user). Counted in the header so the chevron never looks
   *  like "everything went fine". */
  attention?: { failed: number; waiting: number };
  children: ReactNode | (() => ReactNode);
}) {
  const details = () => typeof children === "function" ? children() : children;
  const { tc } = useChatT();
  const id = useId();
  const dialogId = `${id}-dialog`;
  const dialogTitleId = `${id}-dialog-title`;
  const root = useRef<HTMLElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const anchor = useRef<number | null>(null);
  const [choice, setChoice] = useState<boolean | null>(null);
  // Live details open in a modal so inspecting a step never shifts the transcript.
  const [detailOpen, setDetailOpen] = useState(false);
  const list = useRef<HTMLDivElement | null>(null);
  const { categoryCounts, pending, succeeded, failed, thinking, compact, reports, planUpdates, plan,
    codeModeRuns } = processStatus(blocks, streaming, tail);
  const running = streaming && pending.length > 0;
  const active = running || thinking;
  const state = active ? (offline ? "interrupted" : parked ? "waiting" : "running")
    : failed ? "failed" : "completed";
  const live = streaming;
  // null = follow the default: open while a command runs, closed otherwise.
  const open = live ? false : (choice ?? showsRunningCommand(blocks));
  // Keep the container and its key stable across deltas and short-group transitions.
  // While live the group always renders as the folded card (no inline <-> fold flip).
  const folded = live || compact || active || choice !== null;

  useEffect(() => {
    const element = root.current;
    if (!element) return;
    const reveal = () => {
      onInspect?.();
      if (live) setDetailOpen(true);
      else setChoice(true);
    };
    element.addEventListener(REVEAL_PROCESS_BLOCK, reveal);
    return () => element.removeEventListener(REVEAL_PROCESS_BLOCK, reveal);
  }, [onInspect, live]);

  useLayoutEffect(() => {
    if (anchor.current == null || !button.current) return;
    const scroll = button.current.closest<HTMLElement>("[data-chat-scroll]");
    if (scroll) scroll.scrollTop += button.current.getBoundingClientRect().top - anchor.current;
    anchor.current = null;
  }, [open]);

  // The running command is the last row; keep it in view instead of the top of a long group.
  useLayoutEffect(() => {
    if (open && choice === null && list.current) list.current.scrollTop = list.current.scrollHeight;
  }, [open, choice, blocks.length]);

  // 明细弹窗：打开时把焦点放到关闭按钮，Esc 关闭并把焦点还给过程卡头。
  useEffect(() => {
    if (!live || !detailOpen) return;
    closeButton.current?.focus();
    const trigger = button.current;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setDetailOpen(false);
    };
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("keydown", onKey, true);
      trigger?.focus();
    };
  }, [live, detailOpen]);

  const latest = pending.at(-1);
  const action = latest ? [toolLabel(latest.name), processFileName(latest)].filter(Boolean).join(" ") : "";
  const stepTitle = state === "interrupted" ? tc("process.offline")
    : state === "waiting" ? tc("process.waiting")
    : pending.length > 1 && running ? tc("process.parallel", { count: pending.length })
    : running ? tc("process.running", { action })
    : thinking ? tc("process.thinking")
    : failed ? tc("process.totalActions", { count: succeeded + failed })
    : succeeded ? tc("process.completed", { count: succeeded }) : "";
  // 回报与清单进度接在步数后面：一行读出这一步做了什么、收到几份回报、清单
  // 走到哪（方案 A）。
  const reportTitle = reports ? tc("process.reports", { count: reports })
    : planUpdates ? tc("process.planUpdates", { count: planUpdates }) : "";
  const planTitle = plan ? (plan.total != null
    ? tc("process.planProgress", { done: plan.done, total: plan.total })
    : tc("process.planProgressOpen", { done: plan.done })) : "";
  const title = [stepTitle, reportTitle, planTitle].filter(Boolean).join(" · ") || tc("process.reviewed");
  const codeModeTitle = codeModeRuns ? tc("process.codeModeRuns", { count: codeModeRuns }) : "";
  const successTitle = failed && succeeded ? tc("process.succeededCount", { count: succeeded }) : "";
  const failureTitle = failed ? tc("process.failedCount", { count: failed }) : "";
  const toolStats = (["read", "edit", "skill", "command", "other"] as const).flatMap((key) =>
    categoryCounts[key] ? [tc(`process.${key}`, { count: categoryCounts[key] })] : [],
  );
  const stats = active
    ? (failed ? [] : [tc("process.completedCount", { count: succeeded })])
    : toolStats;
  if (codeModeTitle) stats.push(codeModeTitle);
  const statsTitle = stats.join(" · ");
  const previewRows = live ? processPreview(blocks, PREVIEW_ROWS, streaming, tail) : [];
  const detailTitle = [title, successTitle, failureTitle, statsTitle].filter(Boolean).join(" · ");
  const expanded = live ? detailOpen : open;

  return (
    <section ref={root} data-process-blocks={indexes.join(" ")}
      data-process-fold={folded ? "" : undefined}
      data-process-active={active ? "" : undefined}
      data-process-live={live ? "" : undefined}
      data-operation-state={folded ? state : undefined}
      className={folded ? "my-2 min-w-0 rounded-lg bg-card2/50" : "min-w-0"}>
      {folded && (
        <button ref={button} type="button" aria-expanded={expanded} aria-controls={live ? (detailOpen ? dialogId : undefined) : id}
          aria-haspopup={live ? "dialog" : undefined}
          title={detailTitle}
          onClick={() => {
            onInspect?.();
            if (live) { setDetailOpen(true); return; }
            anchor.current = button.current?.getBoundingClientRect().top ?? null;
            setChoice(!open);
          }}
          className="flex h-8 w-full min-w-0 items-center gap-2 rounded-lg px-2 text-left text-meta text-muted hover:bg-card2/50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
          <ChevronRight aria-hidden className={`h-3 w-3 shrink-0 motion-safe:transition-transform ${expanded ? "rotate-90" : ""}`} />
          {state === "running" && (running
            ? <Loader2 aria-hidden className="h-3 w-3 shrink-0 animate-spin text-amber-500" />
            : <Sparkles aria-hidden className="h-3 w-3 shrink-0 text-violet" />)}
          <span className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden whitespace-nowrap">
            <span className="min-w-0 truncate font-medium text-txt/80">{title}</span>
            {successTitle && <span className="shrink-0 text-txt">{successTitle}</span>}
            {failureTitle && (
              <span className="flex shrink-0 items-center gap-1 text-txt">
                <AlertCircle aria-hidden className="h-3 w-3 text-red" />
                {failureTitle}
              </span>
            )}
            {attention && attention.failed > 0 && (
              <span className="flex shrink-0 items-center gap-1 text-txt" title={tc("process.failedTitle")}>
                <AlertCircle aria-hidden className="h-3 w-3 text-red" />
                {tc("process.failedCount", { count: attention.failed })}
              </span>
            )}
            {attention && attention.waiting > 0 && (
              <span className="flex shrink-0 items-center gap-1 text-txt" title={tc("process.waitingTitle")}>
                <HelpCircle aria-hidden className="h-3 w-3 text-amber" />
                {tc("process.waitingCount", { count: attention.waiting })}
              </span>
            )}
          </span>
          {stats.length > 0 && (
            <span data-process-stats className="ml-auto hidden max-w-[45%] shrink-0 truncate whitespace-nowrap text-right text-label text-faint sm:block">
              {stats.map((stat, index) => (
                <span key={stat}>
                  {index > 0 && <span aria-hidden>{" · "}</span>}{stat}
                </span>
              ))}
            </span>
          )}
        </button>
      )}
      {previewRows.length > 0 && (
        <div data-process-preview="" aria-hidden="true"
          onClick={() => { onInspect?.(); setDetailOpen(true); }}
          style={{ height: `${previewRows.length * 1.5}rem` }}
          className="flex cursor-pointer flex-col justify-end overflow-hidden rounded-b-lg border-t border-line/70">
          {previewRows.map((row) => <PreviewRow key={row.key} row={row} />)}
        </div>
      )}
      {!live && (
        <div ref={list} id={id} hidden={folded && !open}
          className={folded ? "max-h-72 min-w-0 overflow-y-auto overscroll-contain border-t border-line/70 px-2 py-1" : undefined}>
          {(!folded || open) && details()}
        </div>
      )}
      {live && detailOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
          onClick={() => setDetailOpen(false)}>
          <div role="dialog" aria-modal="true" aria-labelledby={dialogTitleId} data-process-dialog=""
            onClick={(event) => event.stopPropagation()}
            className="flex max-h-[min(72vh,560px)] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-line bg-panel shadow-2xl">
            <div className="flex shrink-0 items-center gap-2 border-b border-line px-3 py-2">
              <span id={dialogTitleId} className="min-w-0 flex-1 truncate text-body font-medium text-txt">{detailTitle}</span>
              <button ref={closeButton} type="button" onClick={() => setDetailOpen(false)}
                aria-label={tc("process.closeDetail")}
                className="ui-action-icon shrink-0 rounded-md text-muted hover:text-txt">
                <X aria-hidden className="h-4 w-4" />
              </button>
            </div>
            <div data-process-detail="" className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-2 py-2">
              {details()}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
