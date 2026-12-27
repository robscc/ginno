import type { ChatMsg } from "../streamCore";
import { maskPartialSources, stripSources } from "../blocks/sources";

export type AppTurnProps = {
  turnId: string;
  replyId?: string;
  rows: readonly ChatMsg[];
  liveId: string | null;
  parked: boolean;
  offline: boolean;
};

type Phase = "sending" | "working" | "tool" | "streaming" | "waiting" | "offline"
  | "reply" | "complete" | "failed" | "stopped";
export type AppLine = { phase: Phase; text?: string; step?: string };

/** Keep the line scoped to the turn sent from this tab. Only public assistant
 * prose and tool names are displayable. Never project arguments, results or reasoning. */
export function appTurn({ rows, turnId, replyId, liveId, parked, offline }: AppTurnProps): AppLine | null {
  let user: ChatMsg | undefined;
  let reply: ChatMsg | undefined;
  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    // The same reply can receive a new server turn_id after an ask/permission resume.
    if (row.turnId !== turnId && row.id !== replyId) continue;
    if (row.role === "assistant") { reply = row; break; }
    if (row.role === "user") { user = row; break; }
  }
  if (!reply) {
    if (!user) return null;
    if (user.status === "failed") return { phase: "failed" };
    if (user.status === "sending") return { phase: offline ? "offline" : "sending" };
    return { phase: "stopped" };
  }
  const live = reply.id === liveId;
  if (live && parked) return { phase: "waiting" };
  if (live && offline) return { phase: "offline" };
  const blocks = reply.blocks;
  const failed = reply.error || reply.failed;
  if (live && !failed && !reply.stopped) {
    for (let i = blocks.length - 1; i >= 0; i--) {
      const block = blocks[i];
      if (block.kind === "tool" && block.pending) {
        return { phase: "tool", step: block.id ?? String(i), text: block.name };
      }
    }
    for (let i = blocks.length - 1; i >= 0; i--) {
      const block = blocks[i];
      if (block.kind === "tool" || block.kind === "steer" || block.kind === "question") break;
      if (block.kind === "text") {
        const text = maskPartialSources(stripSources(block.text)).trim();
        if (text) return { phase: "streaming", text, step: String(i) };
      }
    }
    return { phase: "working" };
  }
  const text = blocks.flatMap(b => b.kind === "text" ? [stripSources(b.text).trim()] : [])
    .filter(Boolean).join("\n\n");
  if (failed) return { phase: "failed", text };
  if (reply.stopped) return { phase: "stopped", text };
  return text ? { phase: "reply", text } : { phase: "complete" };
}
