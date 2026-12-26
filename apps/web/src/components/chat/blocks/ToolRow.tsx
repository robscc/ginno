import type { ComponentProps, ReactNode } from "react";
import { ChevronRight, Loader2 } from "lucide-react";
import { useChatT } from "./i18n";

export type ToolRowState = "success" | "failed" | "interrupted" | "running" | "waiting";

export function ToolRow({ state, children, ...props }: ComponentProps<"div"> & { state: ToolRowState }) {
  return (
    <div
      {...props}
      data-tool-row=""
      // 2026-12-22 调整（替代 2026-12-19 的「去行边框」）：每个工具块常驻一圈
      // 细边框——展开后的输出/diff 与下方正文不再混淆。成功态也带
      // data-operation-state="completed"，让全局左侧状态边（globals.css）在
      // 所有状态下都可见，而非只有运行/等待/失败。失败仍保留红色边框与底色。
      data-operation-state={state === "success" ? "completed" : state}
      className={`group relative my-1 min-w-0 overflow-hidden rounded-lg border py-0.5 pl-0.5 font-mono text-xs transition-colors hover:bg-card2/40 ${
        state === "failed" ? "border-red-500/40 bg-red-500/[0.04]" : "border-line/80"
      }`}
    >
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
  // running 也必须占同一个 16px 槽位（h-4 w-4）：裸 12px Loader2 会让同列
  // running 行的文字比 success/failed 行左移 4px，预览列表里逐行错位
  // （2026-12-26 用户反馈截图）。
  if (state === "running") return (
    <span aria-hidden className="flex h-4 w-4 shrink-0 items-center justify-center">
      <Loader2 aria-hidden className="h-3 w-3 animate-spin text-amber-500/80" />
    </span>
  );
  const style = state === "failed" ? "bg-red-500/15 text-red-500"
    : state === "interrupted" ? "bg-card2 text-faint"
    : state === "waiting" ? "bg-amber-500/15 text-amber-500"
    : "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400";
  return (
    <span aria-hidden={decorative || undefined} className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] leading-none ${state === "success" ? "bg-transparent text-emerald-600/70 dark:text-emerald-400/70" : style}`}>
      {state === "failed" ? "✗" : state === "interrupted" ? "–" : state === "waiting" ? "…" : "✓"}
    </span>
  );
}
