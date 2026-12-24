import type { ChatMsg } from "../streamCore";

// Spawn-only rows have no transcript UI since the board took over. Keep them
// in the source for report boundaries, out of flex and page budgets.
// Empty rows stay visible: `every` on [] is true and would hide them silently.
export function isSpawnOnlyRow(row: ChatMsg) {
  return row.role === "system" && row.blocks.length > 0 &&
    row.blocks.every((b) => b.kind === "subagent_spawn");
}
