import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import type { OwnerSendAttempt } from "./ownerSendRequest";

type Target = Pick<DelegatedSnapshot, "project_slug" | "session_id" | "id" | "instance_id" | "binding_ref">;
export type ComposerDraft = Readonly<{ text: string; attempt?: OwnerSendAttempt }>;

// Neither a contact's display name nor a phase/revision is a stable recipient identity.
export function composerDraftKey(target: Target, purpose: "guide" | "direct") {
  return "ginno-delegated-composer:v1:" + JSON.stringify([
    target.project_slug, target.session_id, target.id, target.instance_id, target.binding_ref, purpose,
  ]);
}

const empty: ComposerDraft = { text: "" };
export const emptyComposerDraft = () => empty;
const drafts = new Map<string, ComposerDraft>();
const listeners = new Set<() => void>();

export function subscribeComposerDrafts(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

// Keep notes in this browsing session only. The in-memory copy also survives panel unmounts
// when storage is disabled. Each edit has its own identity, including edits back to the same text.
export function readComposerDraft(key: string): ComposerDraft {
  const cached = drafts.get(key);
  if (cached) return cached;
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? "null");
    if (typeof value?.text !== "string" || !value.text) return empty;
    const { text, attempt } = value;
    const restored: ComposerDraft = { text, attempt: attempt && typeof attempt.id === "string"
      && (attempt.command === "owner_send" || attempt.command === "owner_interject")
      ? { command: attempt.command, id: attempt.id, text: text.trim() } : undefined };
    drafts.set(key, restored);
    return restored;
  } catch { return empty; }
}

export function writeComposerDraft(key: string, draft: ComposerDraft) {
  if (draft.text) drafts.set(key, draft);
  else drafts.delete(key);
  try {
    if (draft.text) {
      const { text, attempt } = draft;
      sessionStorage.setItem(key, JSON.stringify({ text, attempt: attempt && { command: attempt.command, id: attempt.id } }));
    } else sessionStorage.removeItem(key);
  } catch {
    // Never restore a stale stored draft after an unsuccessful write.
    try { sessionStorage.removeItem(key); } catch { /* storage is unavailable */ }
  }
  listeners.forEach((listener) => listener());
}

export function clearSubmittedDraft(key: string, submitted: ComposerDraft) {
  if (readComposerDraft(key) === submitted) writeComposerDraft(key, empty);
}
