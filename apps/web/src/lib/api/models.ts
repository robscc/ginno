/**
 * Providers, model configs and agents.
 *
 * Split out of lib/runtime.ts, which re-exports every name unchanged.
 */
import { BASE, H, json } from "./core";
import { currentLocale } from "../../i18n/provider";
import type {
  AgentConfig,
  ModelConfig,
  ModelConfigReference,
  ModelTagRecommendation,
  Providers,
  VerifyResult,
} from "../types";

// ---- providers ----
export async function getProviders() {
  return json<{ default_provider: string; providers: Providers }>(`${BASE}/providers`);
}

export async function verifyProvider(id: string) {
  return json<VerifyResult>(`${BASE}/providers/${id}/verify`, { method: "POST" });
}

export async function searchProbeProvider(id: string) {
  return json<{ ok: boolean; error?: string; latency_ms?: number; text?: string }>(
    `${BASE}/providers/${id}/search_probe`,
    { method: "POST" },
  );
}

// ---- model configs (multi-provider-model-config.md §2) ----
// The settings tab's Model API section talks ONLY to these endpoints; the
// legacy /providers functions above stay exported for their other consumers
// (store, AgentsSettings, GeneralSettings, ChatStream) until the backend
// swap completes.

export async function listModelConfigs() {
  return json<{ ok: boolean; configs: ModelConfig[]; default_config: string }>(
    `${BASE}/model_configs`,
  );
}

// Full-replacement write. Deletion is a PUT with the entry removed
// client-side (no DELETE endpoint). Refusals (still default / still
// referenced) come back HTTP 400 with `references` keyed by config id
// ({agents:[{id,name}], is_default}) — same shape as DELETE; the UI turns
// that into the "why can't I delete this" yellow bar.
export async function putModelConfigs(configs: ModelConfig[], default_config: string) {
  return json<{
    ok: boolean;
    error?: string;
    references?: Record<string, ModelConfigReference>;
    configs?: ModelConfig[];
    default_config?: string;
  }>(`${BASE}/model_configs`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify({ configs, default_config }),
  });
}

// Q4: a passing probe is persisted server-side immediately — the returned
// `config` IS the saved record (merge it into the local list; no extra PUT).
// For edits pass the existing id so the backend updates in place; new drafts
// omit it and get a server-generated id back. Failures are HTTP 200
// {ok:false, error, refs?}.
export async function verifyModelConfig(draft: Partial<ModelConfig>) {
  return json<
    | { ok: true; config: ModelConfig; latency_ms: number }
    | { ok: false; error: string }
  >(`${BASE}/model_configs/verify`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(draft),
  });
}

// ---- agents ----
/** 子代理类型注册表（~/.ginno/agents/subagents/*.md）——Agents 页
 *  Sub-agent models 区块的数据源（model-assignment-design.md §2.3）。
 *  model 为类型 frontmatter 的默认覆盖原文（provider/model 或裸名）；
 *  tools_allow/body 供 Sub-agent types 编辑区回填（spawn 时按白名单收紧
 *  子代工具集——2026-10-12 子代「用不了 MCP」即 implementer 白名单不含
 *  mcp_*，产品内可改）。 */
export interface SubagentTypeInfo {
  revision?: string;
  name: string;
  description: string;
  model: string;
  tools_allow?: string[];
  body?: string;
}
export async function listSubagentTypes() {
  return json<SubagentTypeInfo[]>(`${BASE}/subagent_types`);
}
/** 保存一个类型的编辑（原地改写 md 文件；name 不可改）。tools_allow=[]
 *  = 不收紧（继承全量并集工具集，含 MCP）。 */
export async function updateSubagentType(
  name: string,
  data: Partial<Pick<SubagentTypeInfo, "description" | "tools_allow" | "model" | "body">> & { expected_revision?: string },
) {
  return agentCall<{ ok: boolean; type?: SubagentTypeInfo; error?: string; code?: string }>(
    `${BASE}/subagent_types/${encodeURIComponent(name)}`,
    { method: "PUT", headers: H, body: JSON.stringify(data) },
  );
}
// ---- 智能体目录（agent-product-review v1.3 P04 / P14）----
// 结构化错误体：非 2xx 时把 FastAPI 的 detail（{code,error,...}）摊平到返回值，
// 调用方按 code 细分（AGENT_REVISION_CONFLICT / AGENT_ARCHIVE_BLOCKED / …）。
// 列表行附带 is_default / archived（服务端派生，非配置字段）。
export interface AgentListOptions {
  includeArchived?: boolean;
}
export interface AgentApiError {
  ok: false;
  status: number;
  code?: string;
  error?: string;
  [k: string]: unknown;
}
export type AgentActionResult<T extends object = object> =
  | ({ ok: true; agent: AgentConfig; error?: undefined } & T)
  | AgentApiError;

async function agentCall<T>(input: string, init?: RequestInit): Promise<T> {
  const r = await fetch(input, { ...init, headers: { "X-Ginno-Language": currentLocale(), ...(init?.headers ?? {}) } });
  let body: unknown = {};
  try {
    body = await r.json();
  } catch {
    /* 非 JSON 体 */
  }
  const b = (body ?? {}) as Record<string, unknown>;
  const detail = (b.detail && typeof b.detail === "object" ? b.detail : b) as Record<string, unknown>;
  if (r.status !== undefined && !r.ok) {
    const error = typeof b.detail === "string" ? b.detail : (detail.error as string) ?? (detail.message as string);
    return { ...detail, ok: false, status: r.status, error } as T;
  }
  return { ...detail, ...(detail.ok === undefined ? { ok: r.status === undefined || r.ok } : {}) } as T;
}
const postJ = (body: unknown): RequestInit => ({ method: "POST", headers: H, body: JSON.stringify(body ?? {}) });

export async function listAgents(opts: AgentListOptions = {}) {
  const q = opts.includeArchived ? "?include_archived=true" : "";
  return json<AgentConfig[]>(`${BASE}/agents${q}`);
}
export async function getDefaultAgent() {
  return json<{ id: string | null; source: "explicit" | "first"; configured: string | null }>(`${BASE}/agents/default`);
}
export async function setDefaultAgent(id: string) {
  return agentCall<AgentActionResult>(`${BASE}/agents/${id}/default`, postJ({}));
}
export interface AgentImpact {
  is_default: boolean;
  sessions: { id: string; title: string; archived: boolean; running: boolean }[];
  running: { id: string; title: string }[];
  teams: { id: string; name: string }[];
  schedules: { id: string; name: string; enabled: boolean }[];
  workflows: { id: string; name: string }[];
  blocks: { kind: "running_session" | "schedule"; id: string; name: string }[];
}
export async function getAgentImpact(id: string) {
  return json<AgentImpact>(`${BASE}/agents/${id}/impact`);
}
export async function archiveAgent(id: string, newDefaultId?: string | null) {
  return agentCall<AgentActionResult<{ default_id: string | null }>>(
    `${BASE}/agents/${id}/archive`,
    postJ({ new_default_id: newDefaultId ?? null }),
  );
}
export async function restoreAgent(id: string) {
  return agentCall<AgentActionResult>(`${BASE}/agents/${id}/restore`, postJ({}));
}
export interface CloneAgentOptions {
  new_id?: string;
  name?: string;
  copy_tools?: boolean;
  copy_connectors?: boolean;
  copy_subagent_models?: boolean;
}
export async function cloneAgent(id: string, opts: CloneAgentOptions) {
  return agentCall<AgentActionResult>(`${BASE}/agents/${id}/clone`, postJ(opts));
}
export interface SubagentModelRow {
  type: string;
  description: string;
  tools_allow: string[];
  type_model: string;
  override: { provider: string; model: string } | null;
  effective: { provider: string; model: string; source: "override" | "type" | "parent" };
  invalid_reason: string;
  has_parent: boolean;
}
export interface AgentSubagentModels {
  agent_id: string;
  parent: { provider: string; model: string };
  overridden: number;
  rows: SubagentModelRow[];
}
export async function getAgentSubagentModels(
  id: string,
  parent?: { provider: string; model: string },
) {
  const q = parent ? `?parent_provider=${encodeURIComponent(parent.provider)}&parent_model=${encodeURIComponent(parent.model)}` : "";
  return json<AgentSubagentModels>(`${BASE}/agents/${id}/subagent-models${q}`);
}
export interface SubagentTypeImpact {
  type: string;
  inheriting: { id: string; name: string; archived: boolean }[];
  overriding: { id: string; name: string; archived: boolean }[];
  tools_allow: string[];
}
export async function getSubagentTypeImpact(name: string) {
  return json<SubagentTypeImpact>(`${BASE}/subagent_types/${encodeURIComponent(name)}/impact`);
}
export async function createAgent(data: Partial<AgentConfig>) {
  return agentCall<AgentActionResult>(`${BASE}/agents`, { method: "POST", headers: H, body: JSON.stringify(data) });
}
/** P04-04：描述 → 可编辑草稿。纯生成：不创建、不授权（tools_allow 恒为只读基线，
 *  写工具只出现在 suggested_tools 且 write=true，由用户在表单逐项勾选）。 */
export interface AgentDraft {
  name: string;
  description: string;
  system_prompt: string;
  icon: string;
  color: string;
  tools_allow: string[];
  suggested_tools: { tool: string; write: boolean }[];
}
export async function generateAgentDraft(description: string) {
  return agentCall<{ ok: boolean; draft: AgentDraft; created: boolean; error?: string; code?: string }>(
    `${BASE}/agents/draft`,
    postJ({ description }),
  );
}
export interface UpdateAgentResult {
  ok: boolean;
  agent?: AgentConfig;
  error?: string;
  code?: string;
  status?: number;
  revision?: number;
  saved_at?: number;
  affected_sessions?: number;
  current_revision?: number;
  current?: AgentConfig;
}
export async function updateAgent(id: string, data: Partial<AgentConfig> & { expected_revision?: number }) {
  return agentCall<UpdateAgentResult>(`${BASE}/agents/${id}`, {
    method: "PUT",
    headers: H,
    body: JSON.stringify(data),
  });
}
export async function deleteAgent(id: string) {
  return json<{ ok: boolean }>(`${BASE}/agents/${id}`, { method: "DELETE" });
}
// 服务端校验 order 必须恰好覆盖当前 agent 集合（读-改-写 settings.json）。
export async function reorderAgents(order: string[]) {
  return json<{ ok: boolean; error?: string }>(`${BASE}/agents/reorder`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ order }),
  });
}

// 模型列表「从 API 拉取」: probes the provider's list-models endpoint with a
// config DRAFT (nothing is saved — id not required). HTTP 200 always;
// ok:false carries the error, same convention as verifyModelConfig.
export async function listModelsForConfig(draft: Partial<ModelConfig>) {
  return json<
    | {
        ok: true;
        models: Array<{ id: string; owned_by: string | null }>;
        latency_ms: number;
        model_tag_recommendations?: Record<string, ModelTagRecommendation>;
      }
    | { ok: false; error: string }
  >(`${BASE}/model_configs/list_models`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(draft),
  });
}
