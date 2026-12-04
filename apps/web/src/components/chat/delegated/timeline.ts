import type { DelegatedDraft, DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";

export function parseDelegatedTool(event: DelegatedEvent): { id?: string; tool: string; path?: string; text?: string; error?: string } | null {
  if (event.kind !== "tool") return null;
  try {
    const value = JSON.parse(event.text);
    if (typeof value?.tool !== "string") return null;
    const { tool, id, path, text, error } = value;
    return { tool, id: typeof id === "string" ? id : undefined, path: typeof path === "string" ? path : undefined,
      text: typeof text === "string" ? text : undefined, error: typeof error === "string" ? error : undefined };
  } catch { return null; }
}

function indexStep(index: Map<string, DelegatedEvent[]>, key: string | null | undefined, event: DelegatedEvent) {
  if (!key) return;
  const steps = index.get(key);
  if (steps) steps.push(event);
  else index.set(key, [event]);
}

function sameRefs(a: string[] = [], b: string[] = []) {
  return a.length === b.length && a.every((ref, index) => ref === b[index]);
}

export function projectDelegatedTimeline(events: DelegatedEvent[], draft?: DelegatedDraft | null,
  activeTurn?: string | null, pendingSend?: string) {
  const external: DelegatedEvent[] = [];
  const local: DelegatedEvent[] = [];
  const byRef = new Map<string, DelegatedEvent>();
  const byTurn = new Map<string, DelegatedEvent[]>();
  const byDraft = new Map<string, DelegatedEvent[]>();
  const bySend = new Map<string, DelegatedEvent[]>();
  const completed: DelegatedEvent[] = [];
  for (const event of events) {
    byRef.set(String(event.seq), event);
    if (event.external_id) byRef.set(event.external_id, event);
    const tool = parseDelegatedTool(event);
    if (tool?.id) byRef.set(tool.id, event);
    if (event.kind === "incoming" || event.kind === "outgoing" || event.kind === "self") {
      external.push(event);
      continue;
    }
    local.push(event);
    indexStep(byTurn, event.turn_id, event);
    indexStep(byDraft, event.draft_id, event);
    indexStep(bySend, event.send_key, event);
    if (event.kind === "turn" && event.turn_id && (event.action === "reply" || event.action === "finish")) {
      completed.push(event);
    }
  }

  const placed = new Set<number>();
  function steps(turnId?: string | null, draftId?: string, sendKey?: string) {
    const rows = new Map<number, DelegatedEvent>();
    for (const group of [byTurn.get(turnId ?? ""), byDraft.get(draftId ?? ""), bySend.get(sendKey ?? "")]) {
      for (const event of group ?? []) {
        rows.set(event.seq, event);
        placed.add(event.seq);
      }
    }
    for (const step of [...rows.values()]) {
      for (const reference of step.evidence ?? []) {
        const tool = byRef.get(reference);
        if (tool?.kind === "tool" && tool.seq < step.seq) {
          rows.set(tool.seq, tool);
          placed.add(tool.seq);
        }
      }
    }
    return [...rows.values()].sort((left, right) => left.seq - right.seq);
  }

  const replies = new Map<number, DelegatedEvent[]>();
  let lastSend = 0;
  completed.reverse();
  for (const event of external) {
    if (event.kind !== "outgoing") continue;
    // Older ledgers recorded the final turn and its covered inputs, but did not
    // put a turn ID on the outgoing row. Later turns start after settlement.
    const turnId = event.turn_id ?? completed.find((turn) => turn.seq > lastSend
      && turn.seq < event.seq && sameRefs(turn.ref_ids, event.ref_ids))?.turn_id;
    replies.set(event.seq, steps(turnId, event.draft_id, event.send_key));
    lastSend = event.seq;
  }
  const currentTurn = draft?.turn_id ?? (draft
    ? completed.find((turn) => turn.seq > lastSend && turn.revision === draft.revision)?.turn_id
    : activeTurn ?? bySend.get(pendingSend ?? "")?.find((event) => event.turn_id)?.turn_id);
  const current = steps(currentTurn, draft?.id, pendingSend);
  return { external, local: local.filter((event) => !placed.has(event.seq)), byRef, replies, current };
}

export function hasRevokedDraft(snapshot: DelegatedSnapshot) {
  const latest = [...snapshot.events].reverse().find((event) => event.kind === "draft_revoked" || event.kind === "outgoing");
  return latest?.kind === "draft_revoked";
}
