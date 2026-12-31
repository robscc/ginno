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

import { BookOpen, ChevronDown, ChevronUp, Loader2, RefreshCw, Send, X } from "lucide-react";
import { useTranslations } from "next-intl";
import type { SessionRecapState } from "./useSessionRecap";

function errorText(tc: ReturnType<typeof useTranslations>, error: string): string {
  switch (error) {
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

export function SessionRecapCard({
  state,
  onToggle,
  onDismiss,
  onGenerate,
  onRunStep,
  stepDisabled = false,
}: {
  state: SessionRecapState;
  onToggle: () => void;
  onDismiss: () => void;
  onGenerate: () => void;
  /** 点击下一步的「执行」按钮：把该步文字填入输入框并发送。 */
  onRunStep: (step: string) => void;
  /** parked/压缩中/输入锁定/只读会话：下一步按钮禁用（不误发）。 */
  stepDisabled?: boolean;
}) {
  const tc = useTranslations("chat");
  const { recap, loading, error, expanded, dismissedAt } = state;
  const dismissed = recap ? dismissedAt === recap.generated_at : false;
  if (!recap && !loading && !error) return null;
  if (dismissed && !loading && !error) return null;

  let time = "";
  if (recap) {
    const date = new Date(recap.generated_at * 1000);
    time = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  }

  return (
    <div
      key={recap ? `recap-${recap.generated_at}` : loading ? "loading" : "error"}
      role="region"
      aria-label={tc("recap.title")}
      data-testid="session-recap-card"
      className="anim-slide-in mb-2 rounded-lg border border-violet/25 bg-violet/[0.04] text-xs"
    >
      <div className="flex items-center gap-1.5 px-2.5 py-1.5">
        <BookOpen size={14} aria-hidden className="shrink-0 text-violet" />
        <span className="shrink-0 font-medium text-txt">{tc("recap.title")}</span>
        {recap && (
          <span className="min-w-0 flex-1 truncate text-muted" title={recap.summary}>
            {expanded ? tc("recap.updatedAt", { time }) : recap.summary}
          </span>
        )}
        {loading && (
          <span className="flex min-w-0 flex-1 items-center gap-1 text-muted" role="status">
            <Loader2 size={12} aria-hidden className="animate-spin" />
            <span className="truncate">{tc("recap.loading")}</span>
          </span>
        )}
        {!recap && !loading && error && (
          <span className="min-w-0 flex-1 truncate text-muted">{errorText(tc, error)}</span>
        )}
        <div className="ml-auto flex shrink-0 items-center gap-0.5">
          {!recap && !loading && (
            <button
              type="button"
              onClick={onGenerate}
              title={tc("recap.retry")}
              aria-label={tc("recap.retry")}
              className="rounded p-1 text-muted hover:bg-violet/10 hover:text-violet"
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
              className="rounded p-1 text-muted hover:bg-violet/10 hover:text-violet"
            >
              {expanded ? <ChevronUp size={14} aria-hidden /> : <ChevronDown size={14} aria-hidden />}
            </button>
          )}
          <button
            type="button"
            onClick={onDismiss}
            title={tc("recap.dismiss")}
            aria-label={tc("recap.dismiss")}
            className="rounded p-1 text-faint hover:bg-violet/10 hover:text-txt"
          >
            <X size={13} aria-hidden />
          </button>
        </div>
      </div>
      {recap && error && !loading && (
        <p role="alert" className="px-2.5 pb-1.5 text-muted">{errorText(tc, error)}</p>
      )}
      {recap && expanded && (
        <div className="animate-fade-in border-t border-violet/15 px-2.5 py-2 text-[12px] text-txt">
          <p className="whitespace-pre-wrap leading-relaxed">{recap.summary}</p>
          {recap.next_steps.length > 0 && (
            <div className="mt-1.5">
              <div className="mb-0.5 text-[11px] font-medium text-muted">{tc("recap.nextSteps")}</div>
              <ol className="list-decimal space-y-0.5 pl-4">
                {recap.next_steps.map((step, index) => (
                  <li
                    key={index}
                    data-testid="recap-step"
                    className="group/step break-words leading-relaxed"
                  >
                    <span>{step}</span>
                    <button
                      type="button"
                      onClick={() => onRunStep(step)}
                      disabled={stepDisabled}
                      data-testid="recap-step-run"
                      title={stepDisabled ? tc("recap.runStepDisabled") : tc("recap.runStepHint")}
                      aria-label={tc("recap.runStepAria", { step })}
                      className="ml-1.5 inline-flex whitespace-nowrap align-middle items-center gap-1 rounded-md border border-violet/30 bg-violet/10 px-1.5 py-0.5 text-[11px] font-medium text-violet opacity-0 transition-opacity pointer-events-none group-hover/step:pointer-events-auto group-hover/step:opacity-100 group-focus-within/step:pointer-events-auto group-focus-within/step:opacity-100 focus-visible:opacity-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet hover:bg-violet/20 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <Send size={11} aria-hidden />
                      {tc("recap.runStep")}
                    </button>
                  </li>
                ))}
              </ol>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
