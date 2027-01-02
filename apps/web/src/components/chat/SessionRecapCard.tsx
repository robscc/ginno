"use client";

// SessionRecapCard — expandable "where were we" recap above the composer.
// Presentational: state/triggers live in useSessionRecap (ChatStream).
// Follows the Ginno chat tokens (card / line / muted / violet accent).
//
// 入场动效（2026-12-30）：卡片出现时用共享的 `.anim-slide-in`（淡入 +
// 上移 6px，0.25s ease-out，与 proposeResult 收据同款）；loading → recap
// 换内容时靠 key 变化重放一次入场，而不是硬切换。展开的正文用
// `.animate-fade-in` 做轻微淡入。两套类都已在 `prefers-reduced-motion:
// reduce` 下关闭（globals.css），降级为直接显示。

import { useEffect, useRef, useState } from "react";
import { recapVersion } from "@/lib/recapDismissal";
import { copyText } from "./copyText";
import { BookOpen, Check, ChevronDown, ChevronUp, Copy, ListChecks, Loader2, Pencil, RefreshCw, Send, X } from "lucide-react";
import { useTranslations } from "next-intl";
import type { SessionRecapState } from "./useSessionRecap";

export function recapFeedback(tc: ReturnType<typeof useTranslations>, error: string): string {
  switch (error) {
    case "cached":
      return tc("recap.unchanged");
    case "model_unavailable":
      return tc("recap.errorModel");
    case "insufficient_context":
      return tc("recap.errorEmpty");
    case "network":
      return tc("recap.errorNetwork");
    default:
      return tc("recap.errorFailed");
  }
}

const iconAction = "inline-flex min-h-ui-control min-w-ui-action items-center justify-center rounded-md p-1 text-muted hover:bg-violet/10 hover:text-violet focus-visible:ring-2 focus-visible:ring-violet [@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch";
const stepVisibility = "ml-1.5 inline-flex items-center gap-1 whitespace-nowrap rounded-md px-1.5 py-0.5 align-middle text-xs opacity-0 transition-opacity pointer-events-none group-hover/step:pointer-events-auto group-hover/step:opacity-100 group-focus-within/step:pointer-events-auto group-focus-within/step:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100 [@media(pointer:coarse)]:min-h-ui-touch focus-visible:opacity-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet disabled:cursor-not-allowed disabled:text-faint";

export function SessionRecapCard({
  state,
  onToggle,
  onDismiss,
  onGenerate,
  onRunStep,
  onEditStep,
  hasDraft = false,
  stepDisabled = false,
}: {
  state: SessionRecapState;
  onToggle: () => void;
  onDismiss: () => void;
  onGenerate: () => void;
  /** 点击下一步的「执行」按钮：把该步文字填入输入框并发送。 */
  onRunStep: (step: string) => void;
  /** parked/压缩中/输入锁定/只读会话：下一步按钮禁用（不误发）。 */
  onEditStep: (step: string) => void;
  hasDraft?: boolean;
  stepDisabled?: boolean;
}) {
  const tc = useTranslations("chat");
  const { recap, loading, error, expanded, dismissedVersion } = state;
  if (dismissedVersion && (!recap || recapVersion(recap) === dismissedVersion)) return null;
  if (!recap && !loading && !error) return null;

  let time = "";
  if (recap) {
    const date = new Date(recap.generated_at * 1000);
    const day = date.toDateString() === new Date().toDateString() ? "" : `${date.toLocaleDateString()} `;
    time = `${day}${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  }

  return (
    <div
      key={recap ? recapVersion(recap) : loading ? "loading" : "error"}
      role="region"
      aria-label={tc("recap.title")}
      data-testid="session-recap-card"
      className="anim-slide-in mb-2 rounded-lg border border-violet/25 bg-violet/[0.04] text-xs"
    >
      <div className="flex min-w-0 items-center gap-1.5 px-2.5 py-1">
        <BookOpen size={14} aria-hidden className="shrink-0 text-violet" />
        <span className="shrink-0 font-medium text-txt">{tc("recap.title")}</span>
        {recap && (
          <button type="button" className="min-w-0 flex-1 truncate rounded text-left text-muted hover:text-txt focus-visible:ring-2 focus-visible:ring-violet [@media(pointer:coarse)]:min-h-ui-touch"
            title={recap.summary} onClick={onToggle}>
            {expanded ? tc("recap.updatedAt", { time }) : recap.summary}
          </button>
        )}
        {loading && (
          <span className="flex min-w-0 flex-1 items-center gap-1 text-muted" role="status">
            <Loader2 size={12} aria-hidden className="animate-spin" />
            <span className="truncate">{tc("recap.loading")}</span>
          </span>
        )}
        {!recap && !loading && error && (
          <span className="min-w-0 flex-1 break-words text-muted" role="alert">{recapFeedback(tc, error)}</span>
        )}
        <div className="ml-auto flex shrink-0 items-center gap-0.5">
          {!recap && !loading && (
            <button
              type="button"
              onClick={onGenerate}
              title={tc("recap.retry")}
              aria-label={tc("recap.retry")}
              className={iconAction}
            >
              <RefreshCw size={13} aria-hidden />
            </button>
          )}
          {recap && (
            <button
              type="button"
              onClick={onToggle}
              aria-expanded={expanded}
              title={tc(expanded ? "recap.collapse" : "recap.expand")}
              aria-label={tc(expanded ? "recap.collapse" : "recap.expand")}
              className={iconAction}
            >
              {expanded ? <ChevronUp size={14} aria-hidden /> : <ChevronDown size={14} aria-hidden />}
            </button>
          )}
          <button
            type="button"
            onClick={onDismiss}
            title={tc("recap.dismissHint")}
            aria-label={tc("recap.dismiss")}
            className={iconAction}
          >
            <X size={13} aria-hidden />
          </button>
        </div>
      </div>
      {recap && error && !loading && (
        <p role="alert" className="px-2.5 pb-1.5 text-muted">{recapFeedback(tc, error)}</p>
      )}
      {recap && expanded && (
        <div className="animate-fade-in max-h-[min(36dvh,22rem)] overflow-y-auto overscroll-contain border-t border-violet/15 px-2.5 py-2 text-xs text-txt">
          <p className="whitespace-pre-wrap break-words leading-relaxed">{recap.summary}</p>
          {recap.next_steps.length > 0 && (
            <div className="mt-1.5">
              <div className="mb-0.5 text-xs font-medium text-muted">{tc("recap.nextSteps")}</div>
              <ol className="list-decimal space-y-0.5 pl-4">
                {recap.next_steps.map((step, index) => (
                  <li
                    key={index}
                    data-testid="recap-step"
                    className="group/step break-words leading-relaxed"
                  >
                    <span>{step}</span>
                    {!hasDraft && <button
                      type="button"
                      onClick={() => onRunStep(step)}
                      disabled={stepDisabled}
                      data-testid="recap-step-run"
                      title={stepDisabled ? tc("recap.runStepDisabled") : tc("recap.runStepHint")}
                      aria-label={tc("recap.runStepAria", { step })}
                      className={`${stepVisibility} border border-violet/30 bg-violet/10 font-medium text-violet hover:bg-violet/20`}
                    >
                      <Send size={11} aria-hidden />
                      {tc("recap.runStep")}
                    </button>}
                    <button type="button" disabled={stepDisabled} onClick={() => onEditStep(step)}
                      data-testid="recap-step-edit" className={`${stepVisibility} text-muted hover:bg-hover hover:text-txt`}
                      aria-label={tc("recap.editAria", { step })} title={tc("recap.editHint")}>
                      <Pencil size={11} aria-hidden />
                      {tc(hasDraft ? "recap.append" : "recap.edit")}
                    </button>
                  </li>
                ))}
              </ol>
            </div>
          )}
          <RecapCopies key={recapVersion(recap)} summary={recap.summary} steps={recap.next_steps} />
        </div>
      )}
    </div>
  );
}


function RecapCopies({ summary, steps }: { summary: string; steps: string[] }) {
  const tc = useTranslations("chat");
  const [status, setStatus] = useState<"handoff" | "checklist" | "failed" | null>(null);
  const pending = useRef(0);
  useEffect(() => {
    if (!status) return;
    const timer = setTimeout(() => setStatus(null), 2400);
    return () => clearTimeout(timer);
  }, [status]);
  async function copy(kind: "handoff" | "checklist") {
    const request = ++pending.current;
    const checklist = steps.map(step => `- [ ] ${step}`).join("\n");
    const text = kind === "checklist" ? checklist : checklist ? `${summary}\n\n${tc("recap.nextSteps")}\n${checklist}` : summary;
    const ok = await copyText(text);
    if (request === pending.current) setStatus(ok ? kind : "failed");
  }
  const action = "inline-flex min-h-ui-control items-center gap-1 rounded-md px-1.5 text-muted hover:bg-hover hover:text-txt focus-visible:ring-2 focus-visible:ring-violet [@media(pointer:coarse)]:min-h-ui-touch";
  return <div className="mt-2 flex flex-wrap gap-1 border-t border-line pt-1.5" aria-live="polite">
    <button type="button" className={action} onClick={() => void copy("handoff")}>
      {status === "handoff" ? <Check size={13} aria-hidden /> : <Copy size={13} aria-hidden />}
      {tc(status === "handoff" ? "recap.copied" : steps.length ? "recap.copyHandoff" : "recap.copySummary")}
    </button>
    {steps.length > 0 && <button type="button" className={action} onClick={() => void copy("checklist")}>
      {status === "checklist" ? <Check size={13} aria-hidden /> : <ListChecks size={13} aria-hidden />}
      {tc(status === "checklist" ? "recap.copied" : "recap.copyChecklist")}
    </button>}
    {status === "failed" && <span role="alert" className="self-center text-red">{tc("recap.copyFailed")}</span>}
  </div>;
}
