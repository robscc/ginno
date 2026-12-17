import { BASE, H, jsonStrict } from "./core";

const endpoint = `${BASE}/delegated-chat`;

export interface DelegatedHost {
  project_slug: string;
  session_id: string;
}

export interface DelegatedBinding {
  instance_id: string;
  binding_ref: string;
  account_label: string;
  peer_label: string;
  capabilities?: Record<string, boolean>;
}

export interface DelegatedContact {
  instance_id: string;
  contact_ref: string;
  account_label: string;
  peer_label: string;
  detail?: string | null;
  cached?: boolean;
}

export type DelegatedMode = "review" | "auto" | "full_auto";

export interface DelegatedFeedbackPolicy {
  report: "all" | "decisions";
  calendar_read: boolean;
  adjust_plan: boolean;
}

interface FeedbackReport {
  id: string;
  at: number;
  text: string;
  refs: string[];
}

export interface DelegatedOperation {
  id: string;
  action: {
    kind: "calendar" | "read_file" | "pause_mandate" | "resume_mandate" | "end_mandate" | "guide"
      | "pause_goal" | "resume_goal" | "change_goal" | "pause_item" | "resume_item" | "prioritize_item" | "change_item" | "stop_task";
    text?: string | null;
    start?: string;
    end?: string;
  };
  state: "awaiting_owner" | "queued" | "running" | "done" | "failed" | "stale" | "denied" | "unknown";
  before: string;
  reason: string;
  result?: string | null;
}

export interface DelegatedFeedback {
  policy: DelegatedFeedbackPolicy;
  facts: { key: string; text: string; status: "proposed" | "confirmed" | "withdrawn" | "delivered" | "pending";
    refs: string[]; responsible?: string | null; next_step?: string | null }[];
  latest: FeedbackReport | null;
  question: FeedbackReport | null;
  final: FeedbackReport | null;
  outcome: "achieved" | "partial" | "not_achieved" | null;
  highlights: FeedbackReport[];
  receipts: FeedbackReport[];
  operations: DelegatedOperation[];
  pending: boolean;
  failed: boolean;
}

export type DelegatedFeedbackCommand = { kind: "approve" | "reject" | "pin" | "verify_done" | "verify_not_done"; ref: string }
  | { kind: "answer"; ref: string; text: string } | { kind: "retry" };

export interface DelegatedProfile {
  name: string;
  traits: string;
  samples: string;
  message_count?: number | null;
}

export interface DelegatedDraft {
  contact?: number;
  recipient_ref?: string;
  id: string;
  turn_id?: string | null;
  text: string;
  revision: number;
  reason: string;
  evidence: string[];
  approved: boolean;
  parts?: string[] | null;
  sent_parts?: number;
}

export interface DelegatedEvent {
  contact?: number;
  seq: number;
  kind: string;
  text: string;
  ref_ids?: string[];
  external_id?: string;
  turn_id?: string | null;
  revision?: number;
  basis?: string;
  action?: string;
  draft_id?: string;
  send_key?: string;
  status?: string;
  evidence?: string[];
  source_message_id?: string;
  /** "owner" on outgoing messages the user sent directly while taken over. */
  author?: string;
  decision_id?: string;
  option_id?: string | null;
  /** ISO 8601 time of the record (feat/delegated-inbox-api); null on records written before it existed. */
  at?: string | null;
  /** owner_decision only: which surface settled the question — "panel" (listening window) or "session" (owning session). */
  surface?: string;
}

/** One line of the delegation's step list. `key` is the semantic key ("open" | "peer_reply" |
 *  "decision" | "finish") and the web app supplies the wording; `blocked` = cannot advance until
 *  the owner resolves something (paused, error, delivery to verify, ended). */
export interface DelegatedProgressStep {
  key: string;
  state: "done" | "todo" | "blocked";
}

/** Read-only progress the backend derives for the original session's progress card
 *  (feat/delegated-inbox-api). Optional: older backends omit it and the card shows no steps. */
export interface DelegatedProgress {
  steps: DelegatedProgressStep[];
  /** Text of the last message sent by the user or on the user's behalf; null before the first one. */
  latest_reply: string | null;
}

export const delegatedPhases = [
  "preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken",
  "unknown", "closing", "finished", "expired", "error",
] as const;

export interface DelegatedContactStatus extends Pick<DelegatedBinding, "binding_ref" | "peer_label" | "account_label"> {
  delivery_status?: "idle" | "dispatching" | "accepted" | "failed_before_accept" | "unknown" | "owner_verified_sent" | "owner_verified_not_sent";
  sending?: boolean;
  pending_delivery?: { send_key: string; text: string } | null;
}

export interface DelegatedSnapshot extends DelegatedHost, DelegatedBinding {
  active_recipient_ref?: string;
  contacts?: DelegatedContactStatus[];
  id: string;
  goal: string;
  scope: string;
  mode: DelegatedMode;
  profile: DelegatedProfile | null;
  phase: (typeof delegatedPhases)[number];
  revision: number;
  draft: DelegatedDraft | null;
  question: string | null;
  summary: string | null;
  close_linkage?: boolean;
  close_linkage_result?: {
    todo?: { id: string; title: string; due: string } | null;
    schedule?: { id: string; name: string; at: string } | null;
    skipped_schedule?: string | null;
  } | null;
  events: DelegatedEvent[];
  resources?: string[];
  expires_at?: string | null;
  wait_reason?: "typing" | "silence" | "receipt" | null;
  pending_delivery?: { send_key: string; text: string } | null;
  started?: boolean;
  pause_reason?: string | null;
  active_turn_id?: string | null;
  requires_confirmation?: boolean;
  can_authorize_automatic?: boolean;
  automatic_authorized?: boolean;
  feedback?: DelegatedFeedback | null;
  /** True only while taken over, channel synced and nothing in flight (feat/delegated-actions). */
  can_owner_send?: boolean;
  /** Structured question awaiting the owner; null once answered from any surface. */
  pending_decision?: DelegatedPendingDecision | null;
  progress?: DelegatedProgress | null;
  /** Owner-only reminder (P2 ⑫): remind me N seconds after my last message if the peer has not replied.
   *  It never sends anything to the contact; absent when no reminder is configured. */
  followup?: { remind_after: number; reminded_at: string | null; pending: boolean } | null;
  /** ISO 8601 creation time; null on mandates created before the field existed. */
  created_at?: string | null;
}

export interface CreateDelegatedChat {
  close_linkage?: boolean;
  instance_id: string;
  binding_ref: string;
  goal: string;
  scope: string;
  mode: DelegatedMode;
  profile?: DelegatedProfile;
  resources: string[];
  expires_at?: string;
  replace_token?: string;
  feedback?: DelegatedFeedbackPolicy;
}

export interface DelegatedBindingConflict {
  code: "BINDING_IN_USE";
  same_session: boolean;
  replace_token: string | null;
}

export function delegatedBindingConflict(error: unknown): DelegatedBindingConflict | undefined {
  const failure = error as { ginnoStatus?: number; cause?: Partial<DelegatedBindingConflict> } | null;
  const detail = failure?.cause;
  if (failure?.ginnoStatus === 409 && detail?.code === "BINDING_IN_USE" && typeof detail.same_session === "boolean"
    && (detail.replace_token === null || typeof detail.replace_token === "string" && /^[a-f0-9]{64}$/.test(detail.replace_token))) {
    return { code: detail.code, same_session: detail.same_session, replace_token: detail.replace_token };
  }
}

export type DelegatedAction =
  | { action: "start" | "approve" | "edit"; recipient_ref?: string; draft_id: string; text: string; parts?: string[] }
  | { action: "guide"; text: string; recipient_ref?: string }
  | { action: "guide_from_session"; text: string; source_message_id: string }
  | { action: "regenerate"; draft_id?: string }
  | { action: "set_profile"; profile: DelegatedProfile; save_as?: "contact" | "default" }
  | { action: "set_followup"; remind_after: number | null }
  | { action: "set_mode"; mode: DelegatedMode }
  | { action: "take_over" | "resume" | "authorize_automatic" }
  | { action: "end"; follow_ups?: [{ title: string; due?: string }] }
  | { action: "verify_delivery"; recipient_ref?: string; send_key: string; verification: "sent" | "not_sent" };

export type DelegatedTrial =
  | { action: "preview"; trial: string; profile: DelegatedProfile }
  | { action: "distill"; samples: string };

function query(host: DelegatedHost) {
  return new URLSearchParams({ project_slug: host.project_slug, session_id: host.session_id });
}

function post(body: object): RequestInit {
  return { method: "POST", headers: H, body: JSON.stringify(body) };
}

function checkSnapshot(snapshot: DelegatedSnapshot, host: DelegatedHost, id?: string) {
  if (snapshot?.session_id !== host.session_id || snapshot.project_slug !== host.project_slug
    || typeof snapshot.id !== "string" || (id !== undefined && id !== snapshot.id)
    || !Number.isSafeInteger(snapshot.revision) || !delegatedPhases.includes(snapshot.phase)
    || !Array.isArray(snapshot.events)) {
    throw new Error("Invalid delegated-chat snapshot");
  }
  return snapshot;
}

function validBinding(binding: DelegatedBinding) {
  return Boolean(binding?.instance_id && binding.binding_ref && binding.account_label && binding.peer_label);
}

export async function getDelegatedBindings(signal?: AbortSignal) {
  const directory = await jsonStrict<{ bindings: DelegatedBinding[]; contact_discovery?: boolean }>(
    `${endpoint}/bindings`, { signal, cache: "no-store" });
  return { bindings: directory.bindings.filter(validBinding), canDiscover: directory.contact_discovery === true };
}

export async function discoverDelegatedContacts(host: DelegatedHost, nameOrId: string, signal: AbortSignal) {
  const { contacts } = await jsonStrict<{ contacts: DelegatedContact[] }>(
    `${endpoint}/contacts/search`, { ...post({ ...host, query: nameOrId }), signal });
  return contacts.filter((entry) => entry?.instance_id && entry.contact_ref && entry.account_label && entry.peer_label);
}

export async function authorizeDelegatedContacts(host: DelegatedHost, instanceId: string, signal: AbortSignal) {
  const result = await jsonStrict<{ authorized: boolean }>(`${endpoint}/contacts/authorize`, {
    ...post({ ...host, instance_id: instanceId }), signal,
  });
  if (result.authorized !== true) throw new Error("Chat account authorization did not complete");
}

export async function bindDelegatedContact(host: DelegatedHost, contact: DelegatedContact, signal: AbortSignal) {
  const { instance_id, contact_ref } = contact;
  const binding = await jsonStrict<DelegatedBinding>(`${endpoint}/contacts/bind`,
    { ...post({ ...host, instance_id, contact_ref }), signal });
  if (!validBinding(binding) || binding.instance_id !== instance_id) throw new Error("Invalid delegated-chat binding");
  return binding;
}

export async function listDelegatedChats(host: DelegatedHost, signal?: AbortSignal) {
  const { mandates } = await jsonStrict<{ mandates: DelegatedSnapshot[] }>(`${endpoint}?${query(host)}`, { signal, cache: "no-store" });
  return mandates.map((snapshot) => checkSnapshot(snapshot, host));
}

export async function getDelegatedChat(host: DelegatedHost, id: string, signal?: AbortSignal) {
  const snapshot = await jsonStrict<DelegatedSnapshot>(`${endpoint}/${encodeURIComponent(id)}?${query(host)}`, { signal, cache: "no-store" });
  return checkSnapshot(snapshot, host, id);
}

export async function createDelegatedChat(host: DelegatedHost, data: CreateDelegatedChat, request_id: string) {
  const snapshot = await jsonStrict<DelegatedSnapshot>(endpoint, post({ ...data, ...host, request_id }));
  checkSnapshot(snapshot, host);
  if (snapshot.instance_id !== data.instance_id || snapshot.binding_ref !== data.binding_ref) {
    throw new Error("Invalid delegated-chat binding");
  }
  return snapshot;
}

function actionUrl(id: string) {
  return `${endpoint}/${encodeURIComponent(id)}/actions`;
}

export async function updateDelegatedChat(host: DelegatedHost, current: DelegatedSnapshot, command: DelegatedAction, request_id: string) {
  checkSnapshot(current, host);
  const snapshot = await jsonStrict<DelegatedSnapshot>(actionUrl(current.id), post({
    ...command, ...host, request_id, expected_revision: current.revision,
  }));
  checkSnapshot(snapshot, host, current.id);
  if (snapshot.instance_id !== current.instance_id || snapshot.binding_ref !== current.binding_ref) {
    throw new Error("Delegated-chat binding changed");
  }
  return snapshot;
}

export async function updateDelegatedFeedback(host: DelegatedHost, current: DelegatedSnapshot, command: DelegatedFeedbackCommand, request_id: string) {
  checkSnapshot(current, host);
  const snapshot = await jsonStrict<DelegatedSnapshot>(`${endpoint}/${encodeURIComponent(current.id)}/feedback`,
    post({ ...host, request_id, command }));
  return checkSnapshot(snapshot, host, current.id);
}

export async function trialDelegatedChat(host: DelegatedHost, current: DelegatedSnapshot, command: DelegatedTrial, request_id: string) {
  checkSnapshot(current, host);
  const result = await jsonStrict<{ text: string }>(actionUrl(current.id), post({
    ...command, ...host, request_id, expected_revision: current.revision,
  }));
  if (typeof result.text !== "string") throw new Error("Invalid delegated-chat trial");
  return result.text;
}

// --- Observe-window actions (feat/delegated-observe-ux) -------------------------------
// The calls below are the only places the observe window talks to the backend for
// "send as me", "interject once" and "answer a decision card". Contract: backend
// branch feat/delegated-actions (POST /delegated-chat/{id}/actions).

/** Message sent as the user while the delegation is taken over. */
export type DelegatedOwnerSend =
  | { action: "owner_send"; text: string }
  /** Same send, then Ginno resumes automatically once delivery is confirmed. */
  | { action: "owner_interject"; text: string };

/** A choice made on the pending decision card. `option_id` or `text`, never both. */
export interface DelegatedDecisionChoice {
  decision_id: string;
  option_id?: string;
  text?: string;
}

export interface DelegatedDecisionOption { id: string; label: string; consequence: string }

/** `snapshot.pending_decision` — the one question awaiting the owner, from either surface. */
export interface DelegatedPendingDecision {
  id: string;
  source: "delegate" | "session";
  question: string;
  refs: string[];
  plan?: string | null;
  proposal?: string | null;
  recommendation?: string | null;
  options: DelegatedDecisionOption[];
  quotes: { event_id: string; text: string }[];
}

/** Refusal body of owner_send / owner_interject: {code, message}. */
export type DelegatedSendRefusal = "NOT_TAKEN_OVER" | "SEND_IN_PROGRESS" | "CHANNEL_NOT_READY";

export function delegatedSendRefusal(error: unknown): DelegatedSendRefusal | undefined {
  const code = (error as { cause?: { code?: unknown } } | null)?.cause?.code;
  return code === "NOT_TAKEN_OVER" || code === "SEND_IN_PROGRESS" || code === "CHANNEL_NOT_READY" ? code : undefined;
}

export async function sendDelegatedOwnerMessage(host: DelegatedHost, current: DelegatedSnapshot, command: DelegatedOwnerSend,
  request_id: string) {
  checkSnapshot(current, host);
  const snapshot = await jsonStrict<DelegatedSnapshot>(actionUrl(current.id), post({
    ...command, ...(current.contacts ? { recipient_ref: current.binding_ref } : {}), ...host, request_id, expected_revision: current.revision,
  }));
  return checkSnapshot(snapshot, host, current.id);
}

export async function submitDelegatedDecision(host: DelegatedHost, current: DelegatedSnapshot,
  choice: DelegatedDecisionChoice, request_id: string) {
  checkSnapshot(current, host);
  if (Boolean(choice.option_id) === Boolean(choice.text)) throw new Error("owner_decide requires either option_id or text");
  const body = choice.option_id ? { option_id: choice.option_id } : { text: choice.text };
  const snapshot = await jsonStrict<DelegatedSnapshot>(actionUrl(current.id), post({
    action: "owner_decide", decision_id: choice.decision_id, ...body, ...host, request_id, expected_revision: current.revision,
  }));
  return checkSnapshot(snapshot, host, current.id);
}

// --- Cross-session inbox (feat/delegated-inbox) ------------------------------------------
// GET /delegated-chat/inbox?project_slug= lists every mandate of the project the owner may see,
// with the owning session on each row. `bucket` is the server's grouping: action | active | done.

export type DelegatedInboxBucket = "action" | "active" | "done";
/** Why the owner is expected on this row; semantic keys, the frontend owns the copy. */
export type DelegatedNeedsAction = "decision" | "verify_send" | "confirm_opening" | "review_draft";

export interface DelegatedInboxMessage {
  contact?: number;
  author: "peer" | "owner" | "delegate";
  text: string;
  at: string | null;
}

export interface DelegatedInboxItem {
  contacts?: DelegatedContactStatus[];
  active_recipient_ref?: string;
  id: string;
  /** The session this mandate belongs to. Every action and the observe window use this, never the open session. */
  session_id: string;
  instance_id: string;
  account_label: string;
  peer_label: string;
  goal: string;
  phase: (typeof delegatedPhases)[number];
  bucket: DelegatedInboxBucket;
  needs_action: string[];
  has_pending_decision: boolean;
  pending_delivery: { send_key: string; text: string } | null;
  last_message: DelegatedInboxMessage | null;
  summary: string | null;
  created_at: string | null;
  degraded: boolean;
}

export interface DelegatedInbox {
  items: DelegatedInboxItem[];
  hidden: number;
}

const inboxBuckets: readonly string[] = ["action", "active", "done"];

function checkInboxItem(item: DelegatedInboxItem) {
  if (typeof item?.id !== "string" || typeof item.session_id !== "string" || !inboxBuckets.includes(item.bucket)
    || !delegatedPhases.includes(item.phase) || !Array.isArray(item.needs_action)
    || typeof item.peer_label !== "string" || typeof item.goal !== "string") {
    throw new Error("Invalid delegated-chat inbox entry");
  }
  return item;
}

export async function listDelegatedInbox(projectSlug: string, signal?: AbortSignal, bucket?: DelegatedInboxBucket) {
  const query = new URLSearchParams({ project_slug: projectSlug });
  if (bucket) query.set("bucket", bucket);
  let inbox: DelegatedInbox;
  try {
    inbox = await jsonStrict<DelegatedInbox>(`${endpoint}/inbox?${query}`, { signal, cache: "no-store" });
  } catch (error) {
    // 404 = the project has no data directory yet (fresh install, nothing ever created there):
    // that is an empty inbox, not a failure. Any other status still throws.
    if ((error as { ginnoStatus?: number } | null)?.ginnoStatus === 404) return { items: [], hidden: 0 };
    throw error;
  }
  if (!inbox || !Array.isArray(inbox.items)) throw new Error("Invalid delegated-chat inbox");
  return { items: inbox.items.map(checkInboxItem), hidden: Number(inbox.hidden) || 0 };
}

/**
 * Run one owner action on an inbox row against the mandate's own session. Reads the current
 * snapshot first (the action endpoints want `expected_revision`), then posts the command.
 * `owner_decide` goes through submitDelegatedDecision, everything else through updateDelegatedChat.
 */
export async function actDelegatedInboxRow(projectSlug: string, item: DelegatedInboxItem,
  command: DelegatedAction | { action: "owner_decide"; decision_id: string; option_id?: string; text?: string }, request_id: string) {
  const host = { project_slug: projectSlug, session_id: item.session_id };
  const current = await getDelegatedChat(host, item.id);
  if (command.action === "owner_decide") {
    const { decision_id } = command;
    return submitDelegatedDecision(host, current,
      command.option_id ? { decision_id, option_id: command.option_id } : { decision_id, text: command.text ?? "" }, request_id);
  }
  return updateDelegatedChat(host, current, command as DelegatedAction, request_id);
}
