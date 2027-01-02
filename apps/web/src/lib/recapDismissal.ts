import type { SessionRecap } from "./api/sessions";

// Keep one opaque generation marker per session. Never persist the summary,
// suggestions or prompt here. Legacy recaps have only a seconds timestamp.
const prefix = "ginno.recap.dismissed.v1:";
const fallback = new Map<string, string>();
export const dismissalKey = (sid: string) => prefix + sid;
export const recapVersion = (recap: SessionRecap) => JSON.stringify([
  recap.generated_at, recap.content_hash, recap.model, recap.last_turn_id,
]);

export function readDismissal(sid: string): string | null {
  const pending = fallback.get(sid);
  if (pending) return pending;
  try { return localStorage.getItem(dismissalKey(sid)); }
  catch { return null; }
}

export function saveDismissal(sid: string, version: string) {
  try {
    localStorage.setItem(dismissalKey(sid), version);
    fallback.delete(sid);
  } catch { fallback.set(sid, version); }
}

export function clearDismissal(sid: string) {
  fallback.delete(sid);
  try { localStorage.removeItem(dismissalKey(sid)); } catch { /* disabled storage */ }
}
