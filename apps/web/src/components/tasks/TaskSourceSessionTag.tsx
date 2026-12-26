"use client";

/**
 * 来源会话标签（2026-12-26 任务中心）——任务行与详情共用。
 *
 * 任务中心里「这条后台任务是哪个会话发起的」：展示会话标题，点击跳回该
 * 会话（沿用 AppShell 的 `ginno:open-session` 事件桥，HistoryCard 同款）。
 *
 * 状态纪律（对齐 TaskOriginTag）：
 * - 真正的 `<button>`（不能嵌在行头展开按钮里——TaskRow 是兄弟节点）；
 * - 不可点态（会话已删 / 无来源会话）用非 button 的灰显 span + aria-disabled
 *   表达，不派发事件；
 * - 标题 `min-w-0 truncate` + `title/aria-label` 给全文（标题 + 归档说明 + 短 ID）；
 * - 文字 `text-muted` 11px（沿用既有对比度约定）；
 * - 已归档：仍可点，chip 带归档图标 + tooltip 说明。
 */

import { Archive, MessageSquare } from "lucide-react";
import type { SourceSessionView } from "@/lib/runtime";
import { sourceSessionLabel, type Tr } from "@/lib/taskCenter";

export const TASK_SOURCE_SESSION_TESTID = "task-source-session";

/** 派发「打开会话」事件：AppShell 的 openSession 监听后回工作区并选中该会话。 */
export function openTaskSession(sessionId: string): void {
  if (!sessionId) return;
  window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id: sessionId } }));
}

const CHIP_CLASS =
  "inline-flex min-w-0 max-w-[9rem] items-center gap-1 rounded-full border border-line bg-card px-2 py-0.5 text-[11px] text-muted sm:max-w-[14rem]";

export function TaskSourceSessionTag({ session, tr, showEmpty = false }: {
  session?: SourceSessionView | null;
  /** 不传/空且 showEmpty=false → 不渲染（列表行无来源会话时不占位）。 */
  showEmpty?: boolean;
  tr: Tr;
}) {
  if (!session && !showEmpty) return null;
  const label = sourceSessionLabel(session, tr);
  if (!label.clickable) {
    return (
      <span
        data-testid={TASK_SOURCE_SESSION_TESTID}
        data-session-state={session ? "missing" : "none"}
        aria-disabled="true"
        title={label.full}
        className={`${CHIP_CLASS} opacity-60`}
      >
        <MessageSquare className="h-3 w-3 shrink-0" aria-hidden="true" />
        <span className="min-w-0 truncate">{label.title}</span>
      </span>
    );
  }
  const full = tr("openSession", { title: label.full });
  return (
    <button
      type="button"
      data-testid={TASK_SOURCE_SESSION_TESTID}
      data-session-id={session?.id}
      data-session-state={session?.archived ? "archived" : "ok"}
      title={full}
      aria-label={full}
      onClick={() => session?.id && openTaskSession(session.id)}
      className={`${CHIP_CLASS} transition-colors hover:border-violet hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet`}
    >
      <MessageSquare className="h-3 w-3 shrink-0" aria-hidden="true" />
      <span className="min-w-0 truncate">{label.title}</span>
      {label.note && <Archive className="h-3 w-3 shrink-0" aria-hidden="true" />}
      {label.note && <span className="sr-only">{label.note}</span>}
    </button>
  );
}
