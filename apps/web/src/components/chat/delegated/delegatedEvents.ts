import type { DelegatedHost } from "@/lib/api/delegatedChat";

export interface DelegatedUpdate extends DelegatedHost {
  mandate_id: string;
}

const listeners = new Set<(update: DelegatedUpdate) => void>();

export function subscribeDelegatedUpdates(listener: (update: DelegatedUpdate) => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function dispatchDelegatedUpdate(sid: string, event: Record<string, unknown>) {
  const { session_id, project_slug, mandate_id } = event;
  if (session_id !== sid || typeof project_slug !== "string" || !project_slug
    || typeof mandate_id !== "string" || !mandate_id) return false;
  listeners.forEach((listener) => listener({ session_id, project_slug, mandate_id }));
  return true;
}
