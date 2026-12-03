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

export type DelegatedMode = "review" | "auto";
export interface DelegatedProfile {
  name: string;
  traits: string;
  samples: string;
}

export interface DelegatedDraft {
  id: string;
  text: string;
  revision: number;
  reason: string;
  evidence: string[];
  approved: boolean;
}

export interface DelegatedEvent {
  seq: number;
  kind: string;
  text: string;
  ref_ids?: string[];
  external_id?: string;
  turn_id?: string;
  action?: string;
  draft_id?: string;
  send_key?: string;
  status?: string;
  evidence?: string[];
}

export const delegatedPhases = [
  "preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken",
  "unknown", "finished", "expired", "error",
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
}

export type DelegatedAction =
  | { action: "start" | "approve"; draft_id: string; text: string }
  | { action: "edit"; draft_id: string; text: string }
  | { action: "guide"; text: string }
  | { action: "regenerate"; draft_id?: string }
  | { action: "set_profile"; profile: DelegatedProfile; save_as?: "contact" | "default" }
  | { action: "set_mode"; mode: DelegatedMode }
  | { action: "take_over" | "resume" | "end" }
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

export async function getDelegatedBindings(signal?: AbortSignal) {
  const { bindings } = await jsonStrict<{ bindings: DelegatedBinding[] }>(`${endpoint}/bindings`, { signal });
  return bindings.filter((binding) => binding.instance_id && binding.binding_ref && binding.account_label && binding.peer_label);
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

export async function trialDelegatedChat(host: DelegatedHost, current: DelegatedSnapshot, command: DelegatedTrial, request_id: string) {
  checkSnapshot(current, host);
  const result = await jsonStrict<{ text: string }>(actionUrl(current.id), post({
    ...command, ...host, request_id, expected_revision: current.revision,
  }));
  if (typeof result.text !== "string") throw new Error("Invalid delegated-chat trial");
  return result.text;
}
