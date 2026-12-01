import type { ComponentProps, ReactNode } from "react";
import { ChevronRight, Loader2 } from "lucide-react";
import { useChatT } from "./i18n";

export type ToolRowState = "success" | "failed" | "interrupted" | "running" | "waiting";

export function ToolRow({ state, children, ...props }: ComponentProps<"div"> & { state: ToolRowState }) {
  return (
    <div
      {...props}
      data-operation-state={state === "success" || state === "running" ? undefined : state}
      className={`group relative my-1.5 min-w-0 overflow-hidden rounded-lg border bg-base/40 font-mono text-xs transition-colors hover:border-line2 ${
        state === "failed" ? "border-red-500/30" : "border-line"
      }`}
    >
      {state === "success" && <span aria-hidden className="absolute inset-y-1 left-1 w-0.5 rounded-full bg-emerald-500/50" />}
      {state === "running" && <span aria-hidden className="absolute inset-y-1 left-1 w-0.5 animate-pulse rounded-full bg-amber-500/70" />}
      {children}
    </div>
  );
}

export function ToolRowHeader({ label, preview, expanded, children, ...props }: {
  label: string;
  preview?: string;
  expanded: boolean;
  children: ReactNode;
} & Pick<ComponentProps<"button">, "onClick" | "aria-controls" | "title">) {
  const { tc } = useChatT();
  return (
    <button
      {...props}
      type="button" aria-expanded={expanded} data-reveal-record
      className="flex w-full cursor-pointer items-center gap-1.5 py-1.5 pl-3.5 pr-2.5 text-left transition-colors hover:bg-card2/50 focus-visible:outline focus-visible:-outline-offset-2 focus-visible:outline-violet"
    >
      <ChevronRight aria-hidden className={`h-3 w-3 shrink-0 text-faint motion-safe:transition-transform ${expanded ? "rotate-90" : ""}`} />
      <span data-tool-row-label className="min-w-0 flex-1 truncate text-faint" title={preview || undefined}>
        {tc("tools.prefix")}<span className="font-medium text-txt/80">{label}</span>
        {preview && <span> · {preview}</span>}
      </span>
      {children}
    </button>
  );
}

export const toolRowMetaClass = "ml-auto shrink-0 text-[10px] text-faint";

export function ToolRowStatus({ state, decorative }: { state: ToolRowState; decorative?: boolean }) {
  if (state === "running") return <Loader2 aria-hidden className="h-3 w-3 shrink-0 animate-spin text-amber-500/80" />;
  const style = state === "failed" ? "bg-red-500/15 text-red-500"
    : state === "interrupted" ? "bg-card2 text-faint"
    : state === "waiting" ? "bg-amber-500/15 text-amber-500"
    : "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400";
  return (
    <span aria-hidden={decorative || undefined} className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] leading-none ${style}`}>
      {state === "failed" ? "✗" : state === "interrupted" ? "–" : state === "waiting" ? "…" : "✓"}
    </span>
  );
}
