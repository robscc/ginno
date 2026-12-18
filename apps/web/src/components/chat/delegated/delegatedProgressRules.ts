import type { DelegatedProgressStep, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedDecisionView } from "./observeModel";
import { delegatedEnded, pendingDeliveries } from "./sessionState";

// Pure projections for the progress card shown in the OWNING session's chat flow
// (feat/delegated-progress-card). Nothing here touches React or the backend, so
// vitest pins every rule (see delegatedProgressRules.test.ts).
//
// The card renders from the same DelegatedSnapshot the report card uses: the
// backend pushes `delegated_chat.updated`, useDelegatedChat refreshes the
// mandate, and this file decides what the card shows. No extra event channel.

/** Step semantic keys the backend derives (coordinator._progress). Unknown keys still render, with a generic label. */
export const delegatedCardStepKeys = ["open", "peer_reply", "decision", "finish"] as const;

/** Steps exactly as the backend reported them; null when absent or unusable. Progress is never fabricated. */
export function delegatedCardSteps(snapshot: DelegatedSnapshot): DelegatedProgressStep[] | null {
  const steps = snapshot.progress?.steps;
  if (!Array.isArray(steps)) return null;
  const valid: DelegatedProgressStep[] = [];
  for (const step of steps) {
    if (!step || typeof step.key !== "string" || !step.key) continue;
    valid.push({ key: step.key, state: step.state === "done" || step.state === "blocked" ? step.state : "todo" });
  }
  return valid.length ? valid : null;
}

/** The last message the user (or Ginno for them) sent, when the backend supplies one. */
export function delegatedCardLatestReply(snapshot: DelegatedSnapshot): string | undefined {
  const reply: unknown = snapshot.progress?.latest_reply;
  const text = typeof reply === "string" ? reply : "";
  const trimmed = text.trim();
  return trimmed ? trimmed : undefined;
}

/** Anomaly: a delivery to verify, a broken or unknown mandate, or a deadline that passed. */
export function delegatedCardError(snapshot: DelegatedSnapshot) {
  return Boolean(pendingDeliveries(snapshot).length) || snapshot.phase === "unknown" || snapshot.phase === "error"
    || snapshot.phase === "expired";
}

/** The one structured question awaiting the owner (`snapshot.pending_decision`, from either surface). */
export function delegatedCardDecision(snapshot: DelegatedSnapshot) {
  return delegatedDecisionView(snapshot) !== undefined;
}

/** Wrapping up or ended: `closing` is set once the summary is being written, `finished` once it is reported. */
export function delegatedCardClosed(snapshot: DelegatedSnapshot) {
  return snapshot.phase === "finished" || snapshot.phase === "closing";
}

export type DelegatedCardAlert = "decision" | "error" | "closed";

/** The only three reasons the card calls for attention. Everything else updates quietly. */
export function delegatedCardAlert(snapshot: DelegatedSnapshot): DelegatedCardAlert | null {
  if (delegatedCardError(snapshot)) return "error";
  if (delegatedCardDecision(snapshot)) return "decision";
  if (delegatedCardClosed(snapshot)) return "closed";
  return null;
}

/** The one sentence the alert banner shows, as an i18n key under `delegatedChat.card.alert`. */
export function delegatedCardAlertKey(snapshot: DelegatedSnapshot): string | null {
  const alert = delegatedCardAlert(snapshot);
  if (!alert) return null;
  if (alert === "error") {
    if (pendingDeliveries(snapshot).length) return "error_delivery";
    return snapshot.phase === "expired" ? "error_expired" : snapshot.phase === "unknown" ? "error_unknown" : "error_phase";
  }
  return alert;
}

/** Shown once the delegation has started, and kept after it ends so the card can say it is closed. */
export function delegatedCardVisible(snapshot: DelegatedSnapshot) {
  return snapshot.started === true;
}

/** What the takeover button does: take over while Ginno runs; resume once taken or broken;
 *  nothing once ended. Mirrors the observe window's top bar. */
export function delegatedCardTakeover(snapshot: DelegatedSnapshot): "take_over" | "resume" | null {
  if (delegatedEnded(snapshot)) return null;
  return snapshot.phase === "taken" || snapshot.phase === "error" || snapshot.phase === "unknown" ? "resume" : "take_over";
}
