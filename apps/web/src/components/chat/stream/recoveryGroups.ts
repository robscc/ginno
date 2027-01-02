import type { Block, RecoveryLink } from "../blocks/types";
import type { ChatMsg } from "../streamCore";

// Keep physical rows intact for streaming, find, copy and history pagination.
// A notification may be a standalone row during recovery, then the first
// block of the resumed reply on replay. Only fold it with its exact successor.
export type Segment = { index: number; echo?: number; notice?: number; receipt?: number };

function lastwords(block: Block | undefined) {
  return block?.kind === "task_event" && block.ev === "lastwords" ? block : undefined;
}

function matches(link: RecoveryLink, candidate?: RecoveryLink) {
  return !!candidate && !candidate.backgroundOnly && candidate.recoveryId === link.recoveryId &&
    candidate.sourceTurnId === link.sourceTurnId &&
    (!candidate.resumeTurnId || candidate.resumeTurnId === link.resumeTurnId);
}

function continuation(rows: readonly ChatMsg[], index: number): Segment | undefined {
  const row = rows[index];
  if (row.role !== "assistant" || row.error || row.teamReply || !row.agentId) return;
  const first = lastwords(row.blocks[0]);
  if (!row.turnId?.startsWith("lw-") && !(row.turnId?.startsWith("keep_") && first?.legacyResume)) return;
  const between = rows[index - 1];
  const echo = between?.role === "user" && between.turnId === row.turnId && !between.status &&
    between.blocks.length === 1 && between.blocks[0].kind === "text" &&
    between.blocks[0].text.trimStart().startsWith("[lastwords]") ? index - 1 : undefined;
  let previous = (echo ?? index) - 1;
  let notice: number | undefined;
  let receipt = 0;
  while (lastwords(row.blocks[receipt])) receipt++;
  const link = row.recovery ?? lastwords(row.blocks[receipt - 1])?.recovery;
  if (link) {
    if (link.backgroundOnly || !link.recoveryId || !link.sourceTurnId ||
        link.resumeTurnId !== row.turnId || link.sourceTurnId === row.turnId) return;
    for (let i = 0; i < receipt; i++) {
      if (!matches(link, lastwords(row.blocks[i])?.recovery)) return;
    }
    const pending = rows[previous];
    if (pending && pending.role !== "assistant" && !pending.status && pending.blocks.length === 1 &&
        matches(link, lastwords(pending.blocks[0])?.recovery)) {
      notice = previous;
      previous--;
    }
    if (rows[previous]?.turnId !== link.sourceTurnId) return;
  } else {
    // Legacy: only the original adjacent, single receipt or synthetic echo.
    if (first?.recovery || receipt > 1 || (!first && echo === undefined)) return;
  }
  const prev = rows[previous];
  if (prev?.role !== "assistant" || prev.error || prev.teamReply || prev.agentId !== row.agentId) return;
  return { index, echo, notice, receipt };
}

export function recoveryGroups(rows: readonly ChatMsg[], visible: readonly number[]) {
  const groups: Segment[][] = [];
  for (const index of visible) {
    const segment = continuation(rows, index);
    if (segment) {
      const previous = (segment.notice ?? segment.echo ?? index) - 1;
      const prior = groups.length - (index - previous);
      // No stitching across a paginated edge or a hidden physical row.
      if (groups[prior]?.at(-1)?.index === previous) {
        groups.length = prior + 1;
        groups[prior].push(segment);
        continue;
      }
    }
    groups.push([{ index }]);
  }
  return groups;
}
