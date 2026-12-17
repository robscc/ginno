import {
  createDelegatedChat, delegatedBindingConflict, getDelegatedChat, listDelegatedChats, updateDelegatedChat, updateDelegatedFeedback,
  type CreateDelegatedChat, type DelegatedAction, type DelegatedBindingConflict, type DelegatedFeedbackCommand,
  type DelegatedHost, type DelegatedSnapshot,
} from "@/lib/api/delegatedChat";

import { hasRevokedDraft } from "./timeline";

const requests = { createDelegatedChat, getDelegatedChat, listDelegatedChats, updateDelegatedChat };
type State = {
  loaded: boolean;
  mandates: DelegatedSnapshot[];
  invalidated: ReadonlySet<string>;
  pending: boolean;
  error: { conflict: boolean; detail: string; binding?: DelegatedBindingConflict } | null;
};

export const EMPTY_DELEGATED_STATE: State = { loaded: false, mandates: [], invalidated: new Set(), pending: false, error: null };

export function delegatedEnded(snapshot: DelegatedSnapshot) {
  return snapshot.phase === "finished" || snapshot.phase === "expired";
}

export function delegatedFinalReport(snapshot: DelegatedSnapshot) {
  if (!delegatedEnded(snapshot)) return;
  return snapshot.feedback?.final ?? (snapshot.summary ? { text: snapshot.summary, refs: ["result"] } : undefined);
}

export function pendingDeliveries(snapshot: DelegatedSnapshot) {
  // The top-level pending delivery mirrors contact 0 only. Never join by name or list order.
  return (snapshot.contacts ?? [snapshot]).flatMap((peer) => peer.pending_delivery
    ? [{ peer, delivery: peer.pending_delivery }] : []);
}

export function delegationPeer(item: Pick<DelegatedSnapshot, "contacts" | "active_recipient_ref" | "peer_label">) {
  const target = item.contacts?.find((peer) => peer.pending_delivery || peer.delivery_status === "unknown")
    ?? item.contacts?.find((peer) => peer.binding_ref === item.active_recipient_ref) ?? item.contacts?.[0];
  return target ? displayPeer(item, target) : item.peer_label;
}

export function delegatedAttention(snapshot: DelegatedSnapshot) {
  const report = snapshot.feedback;
  return !!(pendingDeliveries(snapshot).length || report?.question || report?.failed
    || report?.operations.some((op) => op.state === "awaiting_owner" || op.state === "unknown"))
    || ["ready", "review", "decision", "unknown", "error"].includes(snapshot.phase);
}

export function canGuideFromSession(snapshot: DelegatedSnapshot) {
  return !snapshot.contacts && !delegatedEnded(snapshot) && snapshot.phase !== "taken" && snapshot.phase !== "unknown"
    && snapshot.wait_reason !== "receipt" && !snapshot.pending_delivery;
}

function cursor(snapshot: DelegatedSnapshot) {
  return snapshot.events[snapshot.events.length - 1]?.seq ?? 0;
}

export function contactAt(snapshot: DelegatedSnapshot, index?: number) {
  if (!snapshot.contacts) return index === undefined || index === 0 ? snapshot : undefined;
  if (index === undefined || !Number.isInteger(index) || index < 0) return;
  return snapshot.contacts[index];
}

export function draftRecipient(snapshot: DelegatedSnapshot) {
  const draft = snapshot.draft;
  const peer = contactAt(snapshot, draft?.contact);
  if (!peer || ((snapshot.contacts || draft?.recipient_ref) && peer.binding_ref !== draft?.recipient_ref)) return;
  return peer;
}

export function displayPeer(snapshot: Pick<DelegatedSnapshot, "contacts">, peer: Pick<DelegatedSnapshot, "binding_ref" | "peer_label">) {
  const duplicate = snapshot.contacts?.some((other) =>
    other.peer_label === peer.peer_label && other.binding_ref !== peer.binding_ref);
  return duplicate ? `${peer.peer_label} · ${peer.binding_ref}` : peer.peer_label;
}

export function guidanceRecipient(snapshot: DelegatedSnapshot) {
  if (!snapshot.contacts) return snapshot;
  const target = snapshot.contacts.find((peer) => peer.binding_ref === snapshot.active_recipient_ref);
  if (!target || (snapshot.draft && draftRecipient(snapshot)?.binding_ref !== target.binding_ref)) return;
  return target;
}

export function exactDraftAction(action: "start" | "approve", snapshot: DelegatedSnapshot) {
  const draft = snapshot.draft;
  if (snapshot.wait_reason === "receipt" || !draft || draft.revision !== snapshot.revision || draft.approved) return;
  if (snapshot.mode === "full_auto" && (action === "start" || snapshot.phase !== "review")) return;
  if (action === "start" ? snapshot.phase !== "ready" : !["review", "settling"].includes(snapshot.phase)) return;
  const peer = draftRecipient(snapshot);
  if (!peer) return;
  return { action, ...(snapshot.contacts ? { recipient_ref: peer.binding_ref } : {}), draft_id: draft.id, text: draft.text, ...(draft.parts ? { parts: draft.parts } : {}) };
}

export class DelegatedSessionState {
  private state = EMPTY_DELEGATED_STATE;
  private entries = new Map<string, { snapshot: DelegatedSnapshot; order: number }>();
  private listeners = new Set<() => void>();
  private order = 0;
  private lastList = 0;
  private removed = new Map<string, number>();

  constructor(readonly host: DelegatedHost, private api = requests, private requestId = () => crypto.randomUUID()) {}

  get = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private publish(change: Partial<State>) {
    this.state = { ...this.state, ...change };
    this.listeners.forEach((listener) => listener());
  }

  private merge(snapshots: DelegatedSnapshot[], order: number) {
    let changed = false;
    const invalidated = new Set(this.state.invalidated);
    for (const snapshot of snapshots) {
      const previous = this.entries.get(snapshot.id);
      if (order < (this.removed.get(snapshot.id) ?? 0)) continue;
      this.removed.delete(snapshot.id);
      if (previous) {
        const delta = snapshot.revision - previous.snapshot.revision
          || cursor(snapshot) - cursor(previous.snapshot)
          || order - previous.order;
        if (delta < 0) continue;
      }
      if (hasRevokedDraft(snapshot)) invalidated.add(snapshot.id);
      else invalidated.delete(snapshot.id);
      this.entries.set(snapshot.id, { snapshot, order });
      changed = true;
    }
    if (changed) this.publish({ mandates: Array.from(this.entries.values(), ({ snapshot }) => snapshot), invalidated });
  }

  private report(error: unknown) {
    const binding = delegatedBindingConflict(error);
    this.publish({ error: {
      conflict: (error as { ginnoStatus?: number } | null)?.ginnoStatus === 409,
      detail: error instanceof Error ? error.message : String(error),
      ...(binding ? { binding } : {}),
    } });
  }

  clearError = () => this.publish({ error: null });

  async refresh(signal?: AbortSignal, id?: string, reportError = false) {
    const order = ++this.order;
    try {
      const snapshots = id
        ? [await this.api.getDelegatedChat(this.host, id, signal)]
        : await this.api.listDelegatedChats(this.host, signal);
      if (signal?.aborted) return false;
      if (!id) {
        if (order < this.lastList) return true;
        this.lastList = order;
        const received = new Set(snapshots.map((snapshot) => snapshot.id));
        const invalidated = new Set(this.state.invalidated);
        for (const [key, entry] of this.entries) {
          if (received.has(key) || entry.order > order) continue;
          this.entries.delete(key);
          this.removed.set(key, order);
          invalidated.delete(key);
        }
        this.publish({ loaded: true, mandates: Array.from(this.entries.values(), ({ snapshot }) => snapshot), invalidated });
      }
      this.merge(snapshots, order);
      return true;
    } catch (error) {
      if (signal?.aborted) return false;
      if (id && (error as { ginnoStatus?: number } | null)?.ginnoStatus === 404) {
        const previous = this.entries.get(id);
        if (!previous || previous.order <= order) {
          this.removed.set(id, order);
          if (this.entries.delete(id)) {
            const invalidated = new Set(this.state.invalidated);
            invalidated.delete(id);
            this.publish({ mandates: this.state.mandates.filter((item) => item.id !== id), invalidated });
          }
        }
      }
      if (reportError && order === this.order) this.report(error);
      return false;
    }
  }

  private async mutate(run: (requestId: string) => Promise<DelegatedSnapshot>, id?: string) {
    const order = ++this.order;
    this.publish({ pending: true, error: null });
    try {
      const snapshot = await run(this.requestId());
      this.merge([snapshot], order);
      return snapshot;
    } catch (error) {
      this.report(error);
      await this.refresh(undefined, id);
    } finally {
      this.publish({ pending: false });
    }
  }

  create(data: CreateDelegatedChat) {
    if (this.state.pending) return;
    return this.mutate((requestId) => this.api.createDelegatedChat(this.host, data, requestId));
  }

  reportAction(snapshot: DelegatedSnapshot, command: DelegatedFeedbackCommand) {
    if (this.state.pending || !this.entries.has(snapshot.id)) return;
    return this.mutate((requestId) => updateDelegatedFeedback(this.host, snapshot, command, requestId), snapshot.id);
  }

  act(snapshot: DelegatedSnapshot, command: DelegatedAction) {
    if (this.state.pending) return;
    const current = this.entries.get(snapshot.id)?.snapshot;
    if (!current || current.revision !== snapshot.revision || current.phase !== snapshot.phase
      || current.draft?.id !== snapshot.draft?.id || current.draft?.approved !== snapshot.draft?.approved) return;
    if (command.action === "verify_delivery") {
      const matches = pendingDeliveries(current).filter(({ delivery }) => delivery.send_key === command.send_key);
      if (matches.length !== 1 || current.session_id !== snapshot.session_id || current.project_slug !== snapshot.project_slug
        || current.instance_id !== snapshot.instance_id || (current.contacts || command.recipient_ref)
        && matches[0].peer.binding_ref !== command.recipient_ref) return;
    }
    if (current.contacts && command.action === "guide" && (!command.recipient_ref
      || guidanceRecipient(current)?.binding_ref !== command.recipient_ref)) return;
    if (current.contacts && command.action === "edit" && (!command.recipient_ref
      || draftRecipient(current)?.binding_ref !== command.recipient_ref)) return;
    if (command.action === "start" || command.action === "approve") {
      const exact = exactDraftAction(command.action, current);
      if (!exact || exact.recipient_ref !== command.recipient_ref || exact.text !== command.text || exact.draft_id !== command.draft_id
        || JSON.stringify(exact.parts) !== JSON.stringify(command.parts)) return;
    }
    return this.mutate((requestId) => this.api.updateDelegatedChat(this.host, snapshot, command, requestId), snapshot.id);
  }
}
