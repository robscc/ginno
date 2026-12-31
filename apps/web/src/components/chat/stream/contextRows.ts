import type { ChatMsg } from "../streamCore";

// Pure context announcements (compact summary, world-state re-injection,
// context.updated chips) are transient notices, not transcript rows. Rows
// mixed with reports or actionable cards stay in the transcript.
export function isContextOnlyRow(row: ChatMsg) {
  return row.role === "system" && row.blocks.length > 0 &&
    row.blocks.every((b) => b.kind === "context");
}
