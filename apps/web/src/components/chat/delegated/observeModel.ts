import type { DelegatedEvent, DelegatedPendingDecision, DelegatedSnapshot } from "@/lib/api/delegatedChat";

// Pure projections for the observe window. Nothing here talks to React or the
// backend so vitest can pin the behaviour (see observeModel.test.ts).

export type DelegatedSendState = "sent" | "verified" | "sending" | "failed" | "unknown";

/** Delivery state of one message Ginno sent on the user's behalf. */
export function delegatedSendState(event: DelegatedEvent): DelegatedSendState {
  switch (event.status) {
    case "accepted":
    case "sent":
      return "sent";
    case "owner_verified_sent":
      return "verified";
    case "owner_verified_not_sent":
    case "failed_before_accept":
    case "failed":
      return "failed";
    case "unknown":
      return "unknown";
    default:
      return "sending";
  }
}

export type DelegatedChatRow =
  | { kind: "peer"; event: DelegatedEvent }
  | { kind: "assistant"; event: DelegatedEvent; steps: DelegatedEvent[] }
  | { kind: "self"; event: DelegatedEvent }
  | { kind: "private"; event: DelegatedEvent }
  | { kind: "handled"; event: DelegatedEvent }
  | { kind: "notice"; event: DelegatedEvent };

type InlineRow = Extract<DelegatedChatRow, { kind: "private" | "handled" | "notice" }>;
const INLINE_NOTE_KINDS: Record<string, InlineRow["kind"]> = {
  private: "private", owner_decision: "handled", owner_resume: "notice",
};

/** Merge external messages and the user's private notes into one chat flow and
 *  return the process records that belong to no bubble (local execution). */
export function delegatedChatRows(external: DelegatedEvent[], local: DelegatedEvent[], replies: Map<number, DelegatedEvent[]>,
  events: DelegatedEvent[] = local) {
  const rows: DelegatedChatRow[] = [];
  const rest: DelegatedEvent[] = [];
  // Records that belong in the chat flow itself rather than in the process details,
  // wherever they were filed (a private note or an interjection may carry a turn id).
  const notes = events.filter((event) => event.kind in INLINE_NOTE_KINDS);
  const noteBySeq = new Map(notes.map((event) => [event.seq, event] as const));
  const sorted = [...external, ...notes].sort((left, right) => left.seq - right.seq);
  for (const event of sorted) {
    const note = noteBySeq.get(event.seq);
    if (note) rows.push({ kind: INLINE_NOTE_KINDS[note.kind], event: note } as InlineRow);
    else if (event.kind === "outgoing") rows.push({ kind: "assistant", event, steps: replies.get(event.seq) ?? [] });
    else if (event.kind === "incoming") rows.push({ kind: "peer", event });
    else rows.push({ kind: "self", event });
  }
  for (const event of local) if (!noteBySeq.has(event.seq)) rest.push(event);
  return { rows, local: rest };
}

export interface DelegatedProgressStep { key: string; text: string; done: boolean; skipped: boolean }

/** ✓/○ steps built only from data the snapshot already carries (feedback facts,
 *  outcome, summary). Returns null when there is nothing to show — never invents progress. */
export function delegatedProgress(snapshot: DelegatedSnapshot): DelegatedProgressStep[] | null {
  const facts = snapshot.feedback?.facts ?? [];
  if (facts.length) {
    return facts.map((fact) => ({ key: fact.key, text: fact.text,
      done: fact.status === "confirmed" || fact.status === "delivered", skipped: fact.status === "withdrawn" }));
  }
  const ended = snapshot.phase === "finished" || snapshot.phase === "expired";
  if (ended && (snapshot.summary || snapshot.goal)) {
    const achieved = snapshot.feedback?.outcome !== "not_achieved" && snapshot.phase === "finished";
    return [{ key: "goal", text: snapshot.goal, done: achieved, skipped: false }];
  }
  return null;
}

/** The pending decision as shown on the card; `undefined` once answered from any surface. */
export function delegatedDecisionView(snapshot: DelegatedSnapshot): DelegatedPendingDecision | undefined {
  const pending = snapshot.pending_decision;
  return pending && typeof pending.id === "string" && typeof pending.question === "string" ? pending : undefined;
}

export interface DelegatedHandledDecision {
  seq: number;
  decisionId: string | null;
  /** The option's label when an option was chosen, otherwise the owner's own words; may be empty. */
  choice: string;
  optionId: string | null;
  /** "panel" = listening window, "session" = owning session. */
  surface: string | null;
}

/** Decisions already answered (from this window or the owning session), in order. The record
 *  outlives `pending_decision`, so both surfaces can keep showing what was decided and where. */
export function delegatedHandledDecisions(snapshot: DelegatedSnapshot): DelegatedHandledDecision[] {
  return snapshot.events.filter((event) => event.kind === "owner_decision").map((event) => ({
    seq: event.seq, decisionId: typeof event.decision_id === "string" ? event.decision_id : null, choice: event.text,
    optionId: typeof event.option_id === "string" ? event.option_id : null,
    surface: typeof event.surface === "string" ? event.surface : null,
  }));
}

/** Best-effort timestamp for an event. Ledger events carry no clock today; when
 *  the backend adds `at` it is shown, otherwise the caller falls back to ordering. */
export function delegatedEventTime(event: DelegatedEvent): number | undefined {
  const at = (event as { at?: unknown }).at;
  if (typeof at === "number" && Number.isFinite(at)) return at > 1e12 ? at : at * 1000;
  if (typeof at === "string") {
    const parsed = Date.parse(at);
    return Number.isNaN(parsed) ? undefined : parsed;
  }
  return undefined;
}

/** Text under a bubble's sender: HH:mm for today, month and day for anything older, `#seq`
 *  when the record has no clock (older ledgers). One function for both the detached
 *  window and the embedded panel — the timeline is shared. "Today" is decided in `timeZone`
 *  (the app's display zone) so the result does not depend on the machine's zone. */
export function delegatedEventStamp(event: DelegatedEvent, now = Date.now(), locale = "en-US", timeZone?: string): string {
  const time = delegatedEventTime(event);
  if (time === undefined) return `#${event.seq}`;
  const date = new Date(time);
  const day = (value: Date) => new Intl.DateTimeFormat("en-US", { timeZone, year: "numeric", month: "numeric", day: "numeric" }).format(value);
  const sameDay = day(date) === day(new Date(now));
  const options: Intl.DateTimeFormatOptions = sameDay
    ? { hour: "2-digit", minute: "2-digit", hour12: false } : { month: "short", day: "numeric" };
  return new Intl.DateTimeFormat(locale, { ...options, ...(timeZone ? { timeZone } : {}) }).format(date);
}
