/**
 * 私有记忆管理 API（agent-product-review 技术方案 v1.3 §3/§6）。
 *
 * 一个智能体一个面板：条目 CRUD（If-Match 版本）、显式分享、旧文件导入、
 * 提炼待审草稿 accept/reject、记忆边界策略 memory_policy。
 *
 * 纪律：
 * - 读改写型调用一律 `jsonStrict`（非 2xx 抛错，挂 ginnoStatus / cause 结构化体），
 *   绝不把错误体当文档写回。
 * - 保存策略走 PUT /api/agents/{id}，只提交 memory_policy（服务端合并其余字段）。
 * - 前端不生成 entry_id / revision / 时间——全部由 sidecar 生成。
 */
import { BASE, H, jsonStrict } from "./core";

export interface MemoryPolicy {
  read_private: boolean;
  read_global: boolean;
  /** auto = 采集并可自动应用草稿（仅个人）；review = 采集但必须人工接受；off = 不采集 */
  capture: "auto" | "review" | "auto-save" | "off";
  write_target: "agent" | "review";
  /** 团队实例是否可读该智能体的私有记忆（默认 false：团队默认隔离） */
  team_private: boolean;
  /** 团队实例是否允许写 Hindsight 项目 Bank（默认 false） */
  hindsight_write: boolean;
}

export const DEFAULT_MEMORY_POLICY: MemoryPolicy = {
  read_private: true,
  read_global: true,
  capture: "auto",
  write_target: "agent",
  team_private: false,
  hindsight_write: false,
};

export interface MemoryEntry {
  id: string;
  text: string;
  revision: number;
  created: number;
  updated: number;
  source_session: string | null;
  turn_id: string | null;
  actor: string;
  pinned: boolean;
  summary: string;
  /** 无 frontmatter 的旧文件：只读，需显式「导入」后才能编辑 */
  legacy?: boolean;
}

export interface MemoryList {
  ok: boolean;
  agent_id: string;
  revision: number;
  total: number;
  entries: MemoryEntry[];
  pool_entries: number;
}

export interface AgentDraft {
  id: string;
  agent_id: string;
  created_at: number;
  status: "pending" | "accepted" | "rejected";
  pool_entries: number;
  text: string;
  chars: number;
}

export interface AgentWithPolicy {
  id: string;
  name: string;
  memory_policy?: Partial<MemoryPolicy>;
  memory_scope?: string;
}

export class ApiError extends Error {
  status?: number;
  code?: string;
  currentRevision?: number;
  constructor(message: string, status?: number, cause?: unknown) {
    super(message, { cause });
    this.status = status;
    const body = cause as { code?: string; current_revision?: number } | undefined;
    this.code = body?.code;
    this.currentRevision = body?.current_revision;
  }
}

async function call<T>(url: string, init: RequestInit = {}): Promise<T> {
  // Content-Type 只跟请求体走（GET 不带），避免无谓的 CORS 预检。
  const headers = { ...(init.body ? H : {}), ...(init.headers ?? {}) };
  try {
    return await jsonStrict<T>(`${BASE}${url}`, { ...init, headers });
  } catch (err) {
    const e = err as Error & { ginnoStatus?: number; cause?: unknown };
    throw new ApiError(e.message || "request failed", e.ginnoStatus, e.cause);
  }
}

const agentUrl = (agentId: string) => `/agents/${encodeURIComponent(agentId)}`;

export function listAgentMemories(agentId: string, limit = 50, offset = 0) {
  return call<MemoryList>(`${agentUrl(agentId)}/memories?limit=${limit}&offset=${offset}`);
}

export function createAgentMemory(agentId: string, text: string, pinned = false) {
  return call<{ ok: boolean; entry: MemoryEntry }>(`${agentUrl(agentId)}/memories`, {
    method: "POST", body: JSON.stringify({ text, pinned }),
  });
}

/** If-Match 用服务端 revision；冲突时抛 ApiError(409, code=revision_conflict)。 */
export function updateAgentMemory(agentId: string, entryId: string, patch: { text?: string; pinned?: boolean }, revision?: number) {
  const headers: Record<string, string> = {};
  if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
  return call<{ ok: boolean; entry: MemoryEntry }>(`${agentUrl(agentId)}/memories/${entryId}`, {
    method: "PATCH", headers, body: JSON.stringify(patch),
  });
}

export function deleteAgentMemory(agentId: string, entryId: string, revision?: number) {
  const headers: Record<string, string> = {};
  if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
  return call<{ ok: boolean; deleted: string }>(`${agentUrl(agentId)}/memories/${entryId}`, { method: "DELETE", headers });
}

export function shareAgentMemory(agentId: string, entryId: string, revision?: number) {
  const headers: Record<string, string> = {};
  if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
  return call<{ ok: boolean; shared: boolean; duplicate: boolean }>(`${agentUrl(agentId)}/memories/${entryId}/share`, {
    method: "POST", headers, body: JSON.stringify({ confirm: true }),
  });
}

export function importAgentMemory(agentId: string, entryId: string) {
  return call<{ ok: boolean; entry: MemoryEntry }>(`${agentUrl(agentId)}/memories/${entryId}/import`, { method: "POST" });
}

export function listAgentDrafts(agentId: string) {
  return call<{ ok: boolean; drafts: AgentDraft[] }>(`${agentUrl(agentId)}/drafts`);
}

export function buildAgentDraft(agentId: string) {
  return call<{ ok: boolean; draft?: AgentDraft; draft_exists?: boolean; pool_entries?: number; message?: string }>(
    `${agentUrl(agentId)}/drafts`, { method: "POST" });
}

export function acceptAgentDraft(agentId: string, draftId: string, content?: string) {
  return call<{ ok: boolean; entry_id?: string; cleared?: number; error?: string }>(
    `${agentUrl(agentId)}/drafts/${draftId}/accept`, { method: "POST", body: JSON.stringify(content ? { content } : {}) });
}

export function rejectAgentDraft(agentId: string, draftId: string) {
  return call<{ ok: boolean; pool_entries?: number }>(`${agentUrl(agentId)}/drafts/${draftId}/reject`, { method: "POST" });
}

export function getAgentWithPolicy(agentId: string) {
  return call<AgentWithPolicy>(agentUrl(agentId));
}

/** 只提交 memory_policy；服务端合并其余字段并严格校验（坏值 → ok:false，原值不变）。 */
export async function saveMemoryPolicy(agentId: string, policy: MemoryPolicy) {
  const r = await call<{ ok: boolean; error?: string; agent?: AgentWithPolicy }>(agentUrl(agentId), {
    method: "PUT", body: JSON.stringify({ memory_policy: policy }),
  });
  if (!r.ok) throw new ApiError(r.error || "save rejected", 422);
  return r.agent;
}

/** 把服务端返回的策略补齐为完整对象（缺键回退默认，老 agent 文件没有该字段）。 */
export function normalizePolicy(raw?: Partial<MemoryPolicy> | null): MemoryPolicy {
  const out: Record<string, unknown> = { ...DEFAULT_MEMORY_POLICY };
  if (!raw || typeof raw !== "object") return out as unknown as MemoryPolicy;
  for (const key of Object.keys(DEFAULT_MEMORY_POLICY)) {
    const v = raw[key as keyof MemoryPolicy];
    if (v === undefined || v === null) continue;
    const current = out[key];
    if (typeof current === "boolean" && typeof v === "boolean") out[key] = v;
    else if (key === "capture" && ["auto", "review", "auto-save", "off"].includes(v as string)) out[key] = v;
    else if (key === "write_target" && ["agent", "review"].includes(v as string)) out[key] = v;
  }
  return out as unknown as MemoryPolicy;
}

/** 两条互斥约束的展示提示（服务端不强制，面板提示用）。 */
export function policyWarnings(policy: MemoryPolicy, zh: boolean): string[] {
  const out: string[] = [];
  if (policy.capture === "off" && policy.write_target === "agent") {
    out.push(zh ? "采集已关闭：自动提炼不会产生草稿，memory_save 仍按策略写入。" : "Capture is off: no drafts will be produced; memory_save still follows policy.");
  }
  if (policy.team_private && !policy.read_private) {
    out.push(zh ? "团队实例可读私有记忆，但本人会话已关闭私有读取。" : "Team instances may read private memory while this agent's own sessions cannot.");
  }
  return out;
}
