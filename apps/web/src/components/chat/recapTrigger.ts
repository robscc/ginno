// Pure trigger heuristics for the session recap card (no React).
//
// Two automatic triggers:
//  1. a long turn ends (many tool/workflow blocks or a very long answer) —
//     the user likely stepped away and wants a "where are we" recap on return;
//  2. the session is reopened on a later day than the last recap / activity.
// Manual /recap and the composer entry always generate explicitly.
// The runtime caches by covered turn ids + content hash, so duplicate auto
// triggers never bill a second model call.

import type { SessionRecap } from "@/lib/api/sessions";
import type { SessionMeta } from "@/lib/types";
import type { ChatMsg } from "./streamCore";

function blockKind(block: unknown): string {
  return typeof block === "object" && block !== null && typeof (block as { kind?: unknown }).kind === "string"
    ? (block as { kind: string }).kind
    : "";
}

function hasVisibleText(message: ChatMsg): boolean {
  if (message.role !== "user" && message.role !== "assistant") return false;
  for (const block of message.blocks) {
    if (blockKind(block) === "text") {
      const text = (block as { text?: unknown }).text;
      if (typeof text === "string" && text.trim()) return true;
    }
  }
  return false;
}

/** Number of distinct visible turns (user/assistant text rows). */
export function visibleTextTurnCount(messages: readonly ChatMsg[]): number {
  const turns = new Set<string>();
  for (const message of messages) {
    if (!hasVisibleText(message)) continue;
    turns.add(message.turnId || message.id);
  }
  return turns.size;
}

/** A "long" turn: many tool/workflow blocks or a very long visible answer. */
export function isLongAssistantTurn(message: ChatMsg | null | undefined): boolean {
  if (!message || message.role !== "assistant") return false;
  let toolish = 0;
  let visible = 0;
  let textChars = 0;
  for (const block of message.blocks) {
    const kind = blockKind(block);
    if (kind === "thinking" || kind === "reasoning_summary" || kind === "turn_meta" || kind === "llm_call") continue;
    if (kind === "text") {
      visible += 1;
      const text = (block as { text?: unknown }).text;
      if (typeof text === "string") textChars += text.length;
      continue;
    }
    if (kind === "tool" || kind === "workflow" || kind === "run" || kind === "widget" || kind === "question"
      || kind === "subagent" || kind === "code_mode" || kind === "team_reply") {
      toolish += 1;
    }
    visible += 1;
  }
  return toolish >= 4 || visible >= 8 || textChars >= 3000;
}

function localDayStartSeconds(now: Date): number {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
}

/**
 * Should opening this session trigger an automatic recap?
 *
 * - fewer than 2 visible turns: not enough conversation to recap;
 * - a recap generated today: already fresh, skip;
 * - an older recap: came back on a later day, refresh (runtime returns cached
 *   when no new turns exist, so this is free);
 * - no recap yet but the session's last activity is from before today:
 *   returned to an old session next day, generate once.
 */
export function shouldAutoRecapOnOpen(
  recap: SessionRecap | null | undefined,
  session: SessionMeta | null | undefined,
  messages: readonly ChatMsg[],
  now: Date = new Date(),
): boolean {
  if (!session) return false;
  if (visibleTextTurnCount(messages) < 2) return false;
  const todayStart = localDayStartSeconds(now);
  if (recap && typeof recap.generated_at === "number") {
    return recap.generated_at < todayStart;
  }
  const activity = session.last_finished ?? session.last_run_at ?? session.updated ?? session.created ?? 0;
  return typeof activity === "number" && activity > 0 && activity < todayStart;
}
