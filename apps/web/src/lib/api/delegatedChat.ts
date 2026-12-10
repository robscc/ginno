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
}

export const delegatedPhases = [
  "preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken",
  "unknown", "closing", "finished", "expired", "error",
] as const;

export interface DelegatedSnapshot extends DelegatedHost, DelegatedBinding {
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
}

export interface CreateDelegatedChat {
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
  | { action: "start" | "approve" | "edit"; draft_id: string; text: string; parts?: string[] }
  | { action: "guide"; text: string }
  | { action: "guide_from_session"; text: string; source_message_id: string }
  | { action: "regenerate"; draft_id?: string }
  | { action: "set_profile"; profile: DelegatedProfile; save_as?: "contact" | "default" }
  | { action: "set_mode"; mode: DelegatedMode }
  | { action: "take_over" | "resume" | "end" | "authorize_automatic" }
  | { action: "verify_delivery"; send_key: string; verification: "sent" | "not_sent" };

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
