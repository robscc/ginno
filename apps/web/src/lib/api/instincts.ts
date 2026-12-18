/**
 * Instincts（本能）API client —— docs/instincts-design.md §10.2 + agent-product-review §8.1（P12）。
 *
 * P12：本能不能按智能体隔离。所有函数第一个参数是 agentId，请求打到
 * `/api/agents/{agentId}/instincts/…`。没有任何「全库」入口——切换管理对象只是
 * 换 URL，不触发会话 PATCH。
 *
 * Split out of lib/runtime.ts, which re-exports every name unchanged.
 */
import { BASE, H, json, jsonStrict } from "./core";

export interface InstinctEvidence {
  observed: number;
  applied: number;
  uncorrected: number;
  corrected: number;
  last_seen: string;
}

export interface Instinct {
  id: string;
  /** 不可变所有者（服务端按路径写入，不信请求体）。 */
  agent_id?: string;
  trigger: string;
  behavior: string;
  confidence: number;
  domain: string;
  scope: "project" | "global";
  project_slug: string;
  source: string;
  status: "pending" | "active" | "evolved" | "pruned" | "conflict";
  evidence: InstinctEvidence;
  created: string;
  updated: string;
  evolved_to?: string | null;
  revision?: number;
  origin_key?: string;
}

export interface InstinctBody {
  id: string;
  trigger: string;
  behavior: string;
  confidence: number;
  domain: string;
  scope: "project" | "global";
  project_slug: string;
  source: string;
  status: string;
  evidence?: Partial<InstinctEvidence> | null;
}

/** `/api/agents/{id}/instincts` + 可选子路径（id 段做路径编码）。 */
function root(agentId: string, sub = ""): string {
  return `${BASE}/agents/${encodeURIComponent(agentId)}/instincts${sub}`;
}

export async function listInstincts(
  agentId: string,
  params?: {
    project_slug?: string;
    status?: string;
    domain?: string;
    min_confidence?: number;
  },
): Promise<Instinct[]> {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params ?? {})) {
    if (v !== undefined && v !== "") q.set(k, String(v));
  }
  const qs = q.toString();
  return jsonStrict(`${root(agentId)}${qs ? `?${qs}` : ""}`);
}

export async function listObservations(agentId: string, limit = 50): Promise<Record<string, unknown>[]> {
  return json(root(agentId, `/observations?limit=${limit}`));
}

/** observer 状态（管理页状态行）：位点/待分析/上次分析/错误/模型解析。 */
export interface ObserverState {
  agent_id: string;
  enabled: boolean;
  learn: boolean;
  apply: boolean;
  offset: number;
  total: number;
  fresh: number;
  last_analyze_ts: number;
  last_error: string;
  observer_model: string;
  resolved_provider: string;
  min_observations: number;
  correction_min_observations: number;
  analyze_gap_min: number;
  /** 旧全局库盘点（P12 冻结隔离，待审，零注入）。 */
  legacy?: { rules?: number; observations?: number; frozen?: boolean; present?: boolean } | null;
}

export async function getObserverState(agentId: string): Promise<ObserverState> {
  return json(root(agentId, "/observer-state"));
}

export interface AnalyzeResult {
  ok?: boolean;
  skipped?: string;
  fresh?: number;
  created?: number;
  reinforced?: number;
  processed?: number;
  error?: string;
}

/** 立即分析（force 跳过节流）：只分析该智能体的观察流。 */
export async function analyzeInstincts(agentId: string): Promise<AnalyzeResult> {
  return jsonStrict(root(agentId, "/analyze"), { method: "POST", headers: H });
}

export async function createInstinct(agentId: string, body: InstinctBody): Promise<Instinct> {
  return jsonStrict(root(agentId), { method: "POST", headers: H, body: JSON.stringify(body) });
}

export async function updateInstinct(agentId: string, id: string, body: InstinctBody): Promise<Instinct> {
  return jsonStrict(root(agentId, `/${encodeURIComponent(id)}`), {
    method: "PUT",
    headers: H,
    body: JSON.stringify(body),
  });
}

export async function deleteInstinct(agentId: string, id: string, hard = false): Promise<{ ok: boolean }> {
  return jsonStrict(root(agentId, `/${encodeURIComponent(id)}?hard=${hard}`), {
    method: "DELETE",
    headers: H,
  });
}

export interface ConflictPair {
  a: Instinct;
  b: Instinct;
  trigger_overlap: number;
}

export async function listConflicts(agentId: string): Promise<ConflictPair[]> {
  return json(root(agentId, "/conflicts"));
}

export async function freezeConflict(
  agentId: string,
  ids: string[],
): Promise<{ ok: boolean; frozen: number }> {
  return jsonStrict(root(agentId, "/conflicts/freeze"), {
    method: "POST", headers: H, body: JSON.stringify({ ids }),
  });
}

export async function resolveConflict(
  agentId: string,
  keepId: string,
  dropId: string,
): Promise<{ ok: boolean }> {
  return jsonStrict(root(agentId, "/conflicts/resolve"), {
    method: "POST", headers: H, body: JSON.stringify({ keep_id: keepId, drop_id: dropId }),
  });
}

export interface EvolveCluster {
  agent_id?: string;
  scope: string;
  project_slug: string;
  domain: string;
  count: number;
}

export async function listEvolveClusters(agentId: string): Promise<EvolveCluster[]> {
  return json(root(agentId, "/evolve/clusters"));
}

/** 沉淀为该智能体的专属技能**草稿**（审核后才启用，不落公共技能库）。 */
export async function runEvolve(
  agentId: string,
  cluster: EvolveCluster,
): Promise<{ ok: boolean; skill?: string; draft?: boolean }> {
  return jsonStrict(root(agentId, "/evolve"), {
    method: "POST", headers: H,
    body: JSON.stringify({
      scope: cluster.scope, project_slug: cluster.project_slug, domain: cluster.domain,
    }),
  });
}

export interface InstinctDump {
  version: number;
  agent_id: string;
  instincts: Instinct[];
}

export async function exportInstincts(agentId: string): Promise<InstinctDump> {
  return json(root(agentId, "/export"));
}

export interface ImportResult {
  ok: boolean;
  agent_id?: string;
  preview?: boolean;
  added?: number;
  updated?: number;
  skipped?: number;
  would_add?: number;
  would_update?: number;
  would_skip?: number;
  rebuilt_ids?: { from: string; to: string }[];
}

/** 导入到指定智能体。preview=true 只返回计划不落盘；执行只写目标人。 */
export async function importInstincts(
  agentId: string,
  dump: { instincts: Instinct[] },
  preview = false,
): Promise<ImportResult> {
  return jsonStrict(root(agentId, "/import"), {
    method: "POST", headers: H, body: JSON.stringify({ instincts: dump.instincts ?? [], preview }),
  });
}

export interface InstinctPolicy {
  agent_id: string;
  learn: boolean;
  apply: boolean;
}

/** 读写 AgentConfig.instinct_policy（learn=采样/分析；apply=注入）。部分更新。 */
export async function getInstinctPolicy(agentId: string): Promise<InstinctPolicy> {
  return json(root(agentId, "/policy"));
}

export async function updateInstinctPolicy(
  agentId: string,
  patch: Partial<Pick<InstinctPolicy, "learn" | "apply">>,
): Promise<InstinctPolicy> {
  return jsonStrict(root(agentId, "/policy"), {
    method: "PUT", headers: H, body: JSON.stringify(patch),
  });
}

/** 管理页深链：`/instincts?agent_id=<id>`（缺身份时页面先让人选）。 */
export function instinctsHref(agentId: string): string {
  return `/instincts?agent_id=${encodeURIComponent(agentId)}`;
}

/** 缺身份时的默认选择：非归档、有 id 的第一个智能体；没有可用身份返回 ""。 */
export function pickDefaultAgentId(
  agents: { id: string; archived_at?: string | null }[],
): string {
  return agents.find((a) => a.id && !a.archived_at)?.id ?? "";
}
