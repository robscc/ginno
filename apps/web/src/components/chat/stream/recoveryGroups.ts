import type { ChatMsg } from "../streamCore";

// Keep physical rows intact for streaming, find, copy and history pagination.
// Live recovery echoes a synthetic user row. Replay embeds the same receipt
// at the beginning of the resumed assistant row.
export type Segment = { index: number; echo?: number; receipt?: boolean };

export function recoveryGroups(rows: readonly ChatMsg[], visible: readonly number[]) {
  const groups: Segment[][] = [];
  for (const index of visible) {
    const row = rows[index];
    const first = row.blocks[0];
    const receipt = first?.kind === "task_event" && first.ev === "lastwords";
    const between = rows[index - 1];
    const echo = between?.role === "user" && between.turnId === row.turnId &&
      between.blocks.length === 1 && between.blocks[0].kind === "text" &&
      between.blocks[0].text.trimStart().startsWith("[lastwords]");
    const prior = groups[groups.length - (echo ? 2 : 1)];
    const previous = prior?.[prior.length - 1]?.index;
    const prev = rows[previous];
    if (row.role === "assistant" && !row.error && !row.teamReply &&
        (row.turnId?.startsWith("lw-") || (receipt && first.legacyResume && row.turnId?.startsWith("keep_"))) &&
        (receipt || echo) && previous === index - (echo ? 2 : 1) &&
        (!echo || groups[groups.length - 1]?.[0].index === index - 1) &&
        prev?.role === "assistant" && !prev.error && !prev.teamReply &&
        prev.agentId && prev.agentId === row.agentId) {
      if (echo) groups.pop();
      prior.push({ index, echo: echo ? index - 1 : undefined, receipt });
    } else {
      groups.push([{ index }]);
    }
  }
  return groups;
}
