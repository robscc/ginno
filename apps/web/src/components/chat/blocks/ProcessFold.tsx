"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { AlertCircle, ChevronRight, HelpCircle, Loader2, Sparkles } from "lucide-react";
import { toolLabel } from "@/lib/toolLabels";
import { useChatT } from "./i18n";
import type { Block } from "./types";
import { processFileName, processStatus, showsRunningCommand } from "./processGroups";

export const REVEAL_PROCESS_BLOCK = "ginno:reveal-process-block";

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
  children: ReactNode;
}) {
  const { tc } = useChatT();
  const id = useId();
  const root = useRef<HTMLElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const anchor = useRef<number | null>(null);
  const [choice, setChoice] = useState<boolean | null>(null);
  const list = useRef<HTMLDivElement | null>(null);
  const { categoryCounts, pending, succeeded, failed, thinking, compact, reports, planUpdates, plan,
    codeModeRuns } = processStatus(blocks, streaming, tail);
  const running = streaming && pending.length > 0;
  const active = running || thinking;
  const state = active ? (offline ? "interrupted" : parked ? "waiting" : "running")
    : failed ? "failed" : "completed";
  // null = follow the default: open while a command runs, closed otherwise.
  const open = choice ?? showsRunningCommand(blocks);
  // Keep the container and its key stable across deltas and short-group transitions.
  const folded = compact || active || choice !== null;

  useEffect(() => {
    const element = root.current;
    if (!element) return;
    const reveal = () => {
      onInspect?.();
      setChoice(true);
    };
    element.addEventListener(REVEAL_PROCESS_BLOCK, reveal);
    return () => element.removeEventListener(REVEAL_PROCESS_BLOCK, reveal);
  }, [onInspect]);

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

  return (
    <section ref={root} data-process-blocks={indexes.join(" ")}
      data-process-fold={folded ? "" : undefined}
      data-process-active={active ? "" : undefined}
      data-operation-state={folded ? state : undefined}
      className={folded ? "my-2 min-w-0 rounded-lg bg-card2/50" : "min-w-0"}>
      {folded && (
        <button ref={button} type="button" aria-expanded={open} aria-controls={id}
          title={[title, successTitle, failureTitle, statsTitle].filter(Boolean).join(" · ")}
          onClick={() => {
            onInspect?.();
            anchor.current = button.current?.getBoundingClientRect().top ?? null;
            setChoice(!open);
          }}
          className="flex min-h-8 w-full min-w-0 items-center gap-2 rounded-lg px-2 py-1 text-left text-xs text-muted hover:bg-card2/50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
          <ChevronRight aria-hidden className={`h-3 w-3 shrink-0 motion-safe:transition-transform ${open ? "rotate-90" : ""}`} />
          {state === "running" && (running
            ? <Loader2 aria-hidden className="h-3 w-3 shrink-0 animate-spin text-amber-500" />
            : <Sparkles aria-hidden className="h-3 w-3 shrink-0 text-violet" />)}
          <span className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-0.5">
            <span className="min-w-0 max-w-full flex-auto truncate font-medium text-txt/80">{title}</span>
            {successTitle && <span className="whitespace-nowrap text-txt">{successTitle}</span>}
            {failureTitle && (
              <span className="flex items-center gap-1 whitespace-nowrap text-txt">
                <AlertCircle aria-hidden className="h-3 w-3 text-red" />
                {failureTitle}
              </span>
            )}
            {attention && attention.failed > 0 && (
              <span className="flex items-center gap-1 whitespace-nowrap text-txt" title={tc("process.failedTitle")}>
                <AlertCircle aria-hidden className="h-3 w-3 text-red" />
                {tc("process.failedCount", { count: attention.failed })}
              </span>
            )}
            {attention && attention.waiting > 0 && (
              <span className="flex items-center gap-1 whitespace-nowrap text-txt" title={tc("process.waitingTitle")}>
                <HelpCircle aria-hidden className="h-3 w-3 text-amber" />
                {tc("process.waitingCount", { count: attention.waiting })}
              </span>
            )}
          </span>
          {stats.length > 0 && (
            <span data-process-stats className="ml-auto flex max-w-[65%] shrink-0 flex-wrap justify-end gap-x-1 text-right text-[10px] text-faint">
              {stats.map((stat, index) => (
                <span key={stat} className="whitespace-nowrap">
                  {index > 0 && <span aria-hidden>{" · "}</span>}{stat}
                </span>
              ))}
            </span>
          )}
        </button>
      )}
      <div ref={list} id={id} hidden={folded && !open}
        className={folded ? "max-h-72 min-w-0 overflow-y-auto overscroll-contain border-t border-line/70 px-2 py-1" : undefined}>
        {(!folded || open) && children}
      </div>
    </section>
  );
}
