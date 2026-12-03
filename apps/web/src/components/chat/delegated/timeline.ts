import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";

export function projectDelegatedTimeline(events: DelegatedEvent[]) {
  const external: DelegatedEvent[] = [];
  const local: DelegatedEvent[] = [];
  const byRef = new Map<string, DelegatedEvent>();
  for (const event of events) {
    byRef.set(String(event.seq), event);
    if (event.external_id) byRef.set(event.external_id, event);
    if (["incoming", "outgoing", "receipt", "self", "delivery_verified"].includes(event.kind)) {
      external.push(event);
    } else {
      local.push(event);
    }
  }
  return { external, local, byRef };
}

export function hasRevokedDraft(snapshot: DelegatedSnapshot) {
  const latest = [...snapshot.events].reverse().find((event) => event.kind === "draft_revoked" || event.kind === "outgoing");
  return latest?.kind === "draft_revoked";
}
