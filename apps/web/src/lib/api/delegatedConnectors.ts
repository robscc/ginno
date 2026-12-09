import { BASE, H, jsonStrict } from "./core";

const PLUGINS = `${BASE}/delegated-chat/plugins`;
export const installStages = ["clone", "manifest", "protocol"] as const;
export const connectionStages = ["account_binding", "history_read"] as const;
type Phase = "waiting" | "running" | "passed" | "failed";
export type ConnectorMode = "review" | "auto";

export interface DelegatedField {
  id: string;
  label: string;
  secret: boolean;
  required: boolean;
  auto_fill?: boolean;
}

export interface DelegatedPlugin {
  manifest: { id: string; name: string; auto_reply: boolean; contact_discovery?: boolean; fields: DelegatedField[] };
  url: string;
  commit: string;
  revision: number;
  instance_id: string | null;
  status: "unconfigured" | "online" | "offline";
  mode: ConnectorMode;
  values: Record<string, string>;
  secret_fields_set: string[];
}

export interface DelegatedConfig {
  revision: number;
  mode: ConnectorMode;
  values: Record<string, string>;
  secrets: Record<string, string | null>;
}

export interface DelegatedInstall {
  id: string;
  state: "running" | "succeeded" | "failed";
  stages: Record<(typeof installStages)[number], Phase>;
  plugin_id: string | null;
  error: string | null;
}

export interface DelegatedConnectionTest {
  ok: boolean;
  stages: Record<(typeof connectionStages)[number], Phase>;
  error: string | null;
}

interface DelegatedAuthorization {
  connection: DelegatedConnectionTest;
  resolved_values: Record<string, string>;
}

export function delegatedErrorCode(error: unknown): string | null {
  const cause: unknown = error instanceof Error ? error.cause : null;
  if (cause && typeof cause === "object" && "code" in cause && typeof cause.code === "string") {
    return cause.code;
  }
  return null;
}

export function isLegacyPluginEndpoint(error: unknown): boolean {
  // Older runtimes match /plugins as a mandate ID and require both owner query fields.
  if (!(error instanceof Error) || (error as Error & { ginnoStatus?: number }).ginnoStatus !== 422 || !Array.isArray(error.cause)) return false;
  const issues = error.cause;
  return ["project_slug", "session_id"].every((key) => issues.some(
    (issue: { type?: string; loc?: string[] } | null) => issue?.type === "missing" && issue.loc?.[0] === "query" && issue.loc?.[1] === key,
  ));
}

export function listDelegatedPlugins(signal?: AbortSignal) {
  return jsonStrict<{ plugins: DelegatedPlugin[] }>(PLUGINS, { signal });
}

export function startDelegatedInstall(url: string) {
  return jsonStrict<DelegatedInstall>(`${PLUGINS}/installations`, {
    method: "POST", headers: H, body: JSON.stringify({ url }),
  });
}

export function startDelegatedUpdate(id: string, revision: number) {
  return jsonStrict<DelegatedInstall>(`${PLUGINS}/${encodeURIComponent(id)}/updates`, {
    method: "POST", headers: H, body: JSON.stringify({ revision }),
  });
}

export function getDelegatedInstall(id: string, signal: AbortSignal) {
  return jsonStrict<DelegatedInstall>(`${PLUGINS}/installations/${encodeURIComponent(id)}`, { signal });
}

export function testDelegatedPlugin(id: string, config: DelegatedConfig) {
  return jsonStrict<DelegatedConnectionTest>(`${PLUGINS}/${encodeURIComponent(id)}/test`, {
    method: "POST", headers: H, body: JSON.stringify(config),
  });
}

export function authorizeDelegatedPlugin(id: string, config: DelegatedConfig) {
  return jsonStrict<DelegatedAuthorization>(`${PLUGINS}/${encodeURIComponent(id)}/authorize`, {
    method: "POST", headers: H, body: JSON.stringify(config),
  });
}

export function saveDelegatedPlugin(id: string, config: DelegatedConfig) {
  return jsonStrict<DelegatedPlugin>(`${PLUGINS}/${encodeURIComponent(id)}/config`, {
    method: "PUT", headers: H, body: JSON.stringify(config),
  });
}
