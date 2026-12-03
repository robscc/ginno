import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";

export function projectDelegatedTimeline(events: DelegatedEvent[]) {
  const external: DelegatedEvent[] = [];
  const local: DelegatedEvent[] = [];
  const byRef = new Map<string, DelegatedEvent>();
  const firstEventForTurn = new Map<string, DelegatedEvent>();
  for (const event of events) {
    byRef.set(String(event.seq), event);
    if (event.external_id) byRef.set(event.external_id, event);
    if (["incoming", "outgoing", "receipt", "self"].includes(event.kind)) {
      external.push(event);
      continue;
    }
    if (event.kind !== "turn" || !event.turn_id) {
      local.push(event);
      continue;
    }
    const first = firstEventForTurn.get(event.turn_id);
    if (!first) firstEventForTurn.set(event.turn_id, event);
    // The current coordinator also emits append in a generic turn entry.
    if (event.text === "本轮结束时有更新，已安排合并重拟") {
      local.push({ ...event, kind: "append" });
    } else if (first && event.action) {
      const absorbed = event.ref_ids?.filter((id) => {
        const source = byRef.get(id);
        return source?.kind === "incoming" && source.seq > first.seq;
      });
      local.push(absorbed?.length ? { ...event, kind: "steering" } : event);
    } else {
      local.push(event);
    }
  }
  return { external, local, byRef };
}

/** A removed draft may have been accepted, or it may have lost authorization. */
export function wasDraftInvalidated(previous: DelegatedSnapshot, current: DelegatedSnapshot) {
  if (!previous.draft || previous.draft.id === current.draft?.id || current.revision <= previous.revision) return false;
  const cursor = previous.events[previous.events.length - 1]?.seq ?? 0;
  return !current.events.some((event) => event.seq > cursor && event.kind === "outgoing" && event.text === previous.draft?.text);
}
