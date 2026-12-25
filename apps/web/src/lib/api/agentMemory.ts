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
  /** auto = 被动采集 → 提炼草稿先审（老智能体默认）；auto-save = 新记忆提炼成功即存入本人私有记忆
   *  （新建 / 新装默认；纠正与冲突仍待审）；review = 不被动采集，只有显式 memory_save 进候选；off = 不采集 */
  capture: "auto" | "review" | "auto-save" | "off";
  /** agent = 显式 memory_save 直接进本人私有记忆（且允许 auto-save 自动应用）；
   *  review（默认）= 显式保存与提炼结果都只做候选，人工接受后才成为记忆 */
  write_target: "agent" | "review";
  /** 团队实例是否可读该智能体的私有记忆（默认 false：团队默认隔离） */
  team_private: boolean;
  /** 团队实例是否允许写 Hindsight 项目 Bank（默认 false） */
  hindsight_write: boolean;
}

/** 与服务端 DEFAULT_MEMORY_POLICY 一致（2026-12-19 起新建智能体 / 新装默认全自动）；只用于补缺键，
 *  老智能体的策略由服务端原样返回，不会经这里被改写。 */
export const DEFAULT_MEMORY_POLICY: MemoryPolicy = {
  read_private: true,
  read_global: true,
  capture: "auto-save",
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
  state?: import("./memoryP1").FactState;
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
  sources?: Omit<import("./memoryP1").SourceRef, "turn_id">[];
}

export interface AgentWithPolicy {
  revision: number;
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
    this.code = body?.code ?? (cause as {detail?: {code?: string}})?.detail?.code;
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
  return call<{ ok: boolean; entry: MemoryEntry }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}`, {
    method: "PATCH", headers, body: JSON.stringify(patch),
  });
}

export function deleteAgentMemory(agentId: string, entryId: string, revision?: number) {
  const headers: Record<string, string> = {};
  if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
  return call<{ ok: boolean; deleted: string }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}`, { method: "DELETE", headers });
}

export function shareAgentMemory(agentId: string, entryId: string, revision?: number) {
  const headers: Record<string, string> = {};
  if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
  return call<{ ok: boolean; shared: boolean; duplicate: boolean }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}/share`, {
    method: "POST", headers, body: JSON.stringify({ confirm: true }),
  });
}

export function importAgentMemory(agentId: string, entryId: string) {
  return call<{ ok: boolean; entry: MemoryEntry }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}/import`, { method: "POST" });
}

export function listAgentDrafts(agentId: string, pendingOnly = false) {
  return call<{ ok: boolean; drafts: AgentDraft[] }>(`${agentUrl(agentId)}/drafts${pendingOnly ? "?status=pending" : ""}`);
}

export function buildAgentDraft(agentId: string) {
  return call<{ ok: boolean; draft?: AgentDraft; draft_exists?: boolean; pool_entries?: number; message?: string }>(
    `${agentUrl(agentId)}/drafts`, { method: "POST" });
}

export function acceptAgentDraft(agentId: string, draftId: string, content?: string) {
  return call<{ ok: boolean; entry_id?: string; cleared?: number; error?: string }>(
    `${agentUrl(agentId)}/drafts/${encodeURIComponent(draftId)}/accept`, { method: "POST", body: JSON.stringify(content ? { content } : {}) });
}

export function rejectAgentDraft(agentId: string, draftId: string) {
  return call<{ ok: boolean; pool_entries?: number; error?: string }>(`${agentUrl(agentId)}/drafts/${encodeURIComponent(draftId)}/reject`, { method: "POST" });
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

/** 只提交要改的几个策略字段（全自动开关：capture + write_target），服务端按该智能体现有策略合并其余键——
 *  老用户的关闭 / 仅显式 / 先审不会被默认值覆盖。一次请求，两字段。 */
export async function saveMemoryPolicyFields(agentId: string, fields: Partial<MemoryPolicy>, expectedRevision: number) {
  if (!Number.isSafeInteger(expectedRevision) || expectedRevision < 0) throw new ApiError("Missing agent revision");
  const r = await call<{ ok: boolean; error?: string; agent?: AgentWithPolicy }>(agentUrl(agentId), {
    method: "PUT", body: JSON.stringify({ memory_policy: fields, expected_revision: expectedRevision }),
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

// ---- 团队记忆（api/team_memory.py：候选审核 + 私有条目授权）----
// 读改写一律 jsonStrict（经 call）：非 2xx 抛 ApiError，错误体绝不当作文档。

export interface TeamMemoryCandidate {
  id: string;
  session_id: string;
  agent_id: string;
  instance_id: string;
  team_id: string;
  team_role: string;
  timestamp: number;
  content: string;
  cited: boolean;
  tags?: string[];
  turn_id?: string;
}

export interface TeamMemoryCandidates {
  ok: boolean;
  team_id: string;
  total: number;
  candidates: TeamMemoryCandidate[];
}

export interface TeamPrivateMemoryGrant {
  /** "main" 或 "member:<instance_id>" */
  scope: string;
  agent_id: string;
  entries: string[];
  /** 已授权但条目已被删除：不再生效，仅提示 */
  stale_entries: string[];
}

export function listTeamMemoryCandidates(teamId: string) {
  return call<TeamMemoryCandidates>(`/teams/${encodeURIComponent(teamId)}/memory-candidates`);
}

/** 调用方（弹窗）负责确认步骤；accept 一律带 confirm:true，target="team" 才进 TEAM.md。 */
export function reviewTeamMemoryCandidates(
  teamId: string, ids: string[], action: "accept" | "reject", target: "notes" | "team" = "notes",
) {
  return call<{ ok: boolean; resolved: Array<{ id: string; action: string; target: string }>; pending: number }>(
    `/teams/${encodeURIComponent(teamId)}/memory-candidates/review`,
    { method: "POST", body: JSON.stringify({ ids, action, target, confirm: action === "accept" }) },
  );
}

export function listTeamPrivateMemoryGrants(teamId: string) {
  return call<{ ok: boolean; grants: TeamPrivateMemoryGrant[]; hint?: string }>(
    `/teams/${encodeURIComponent(teamId)}/private-memory`,
  );
}

/** 每群每实例明确选择条目；传 [] 即撤销。PUT 体自带 confirm:true（点击保存即确认）。 */
export function setMemberPrivateMemory(teamId: string, instanceId: string, entries: string[]) {
  return call<{ ok: boolean; instance_id: string; granted: string[] }>(
    `/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/private-memory`,
    { method: "PUT", body: JSON.stringify({ entries, confirm: true }) },
  );
}

export function setMainPrivateMemory(teamId: string, entries: string[]) {
  return call<{ ok: boolean; granted: string[] }>(
    `/teams/${encodeURIComponent(teamId)}/private-memory`,
    { method: "PUT", body: JSON.stringify({ entries, confirm: true }) },
  );
}

/** 两条互斥约束的展示提示（服务端不强制，面板提示用）。 */
export function policyWarnings(policy: MemoryPolicy, zh: boolean): string[] {
  const out: string[] = [];
  if (policy.capture === "off" && policy.write_target === "agent") {
    out.push(zh ? "采集已关闭：自动提炼不会产生草稿，memory_save 仍按策略写入。" : "Capture is off: no drafts will be produced; memory_save still follows policy.");
  }
  if (policy.capture === "auto-save" && policy.write_target === "review") {
    out.push(zh ? "自动保存需要写入去向为「本人记忆」：当前只做候选，提炼结果不会自动应用。"
      : "Auto-save needs write target \"own memory\": with \"review\" nothing is applied automatically.");
  }
  if (policy.capture === "auto-save" && policy.write_target === "agent") {
    out.push(zh ? "全新的记忆提炼成功后直接进入本人私有记忆；纠正和冲突仍进待审。每次自动保存都可撤销。"
      : "Brand-new distilled facts go straight into this agent's private memory; corrections and conflicts still wait for review. Every automatic save can be undone.");
  }
  if (policy.team_private && !policy.read_private) {
    out.push(zh ? "团队实例可读私有记忆，但本人会话已关闭私有读取。" : "Team instances may read private memory while this agent's own sessions cannot.");
  }
  return out;
}

/** Never combine pages from different snapshots, even when the total is unchanged. */
export async function allAgentMemories(agentId: string): Promise<MemoryList> {
  for (let attempt = 0; attempt < 3; attempt++) {
    const first = await listAgentMemories(agentId, 200);
    const rows: MemoryEntry[] = [];
    const ids = new Set<string>();
    let page = first;
    while (page.ok && page.agent_id === agentId && page.revision === first.revision && page.total === first.total) {
      if (!Number.isSafeInteger(first.revision) || !Number.isSafeInteger(first.total) || !Array.isArray(page.entries)) break;
      for (const row of page.entries) { ids.add(row.id); rows.push(row); }
      if (ids.size !== rows.length || rows.length > first.total) break;
      if (rows.length === first.total) return { ...first, entries: rows };
      if (!page.entries.length) break;
      page = await listAgentMemories(agentId, 200, rows.length);
    }
  }
  throw new ApiError("Inconsistent memory pages", 409, { code: "revision_conflict" });
}

export type MemoryEdit = Pick<MemoryEntry, "id" | "revision" | "text">;
export type DocumentText = { content: string; revision: string };
export type GlobalMemory = DocumentText & { versions: { id: string; at: number; bytes: number }[] };
export type MemoryIndex = DocumentText & { editable: boolean; before: string; generated: string; after: string };
export type MemoryPreview = {
  simulation: true; agent_id: string; mode: string; read_private: boolean; read_global: boolean;
  text: string; budget: number; truncated: boolean; selected_ids: string[];
  skipped: { entry_id?: string; scope?: string; reason: string }[];
};

async function documentCall<T>(url: string, method = "GET", revision?: string | number, data?: unknown) {
  if (method !== "GET" && !String(revision ?? "").trim()) throw new ApiError("Missing revision");
  const result = await call<T & {ok: boolean}>(url, {
    method, cache: "no-store", headers: revision === undefined ? {} : { "If-Match": `"${revision}"` },
    body: JSON.stringify(data),
  });
  if (result.ok !== true) throw new ApiError("Memory request failed");
  return result;
}
export const editMemories = (id: string, revision: number, entries: MemoryEdit[]) =>
  documentCall<{ revision: number; entries: MemoryEntry[] }>(`${agentUrl(id)}/memories`, "PATCH", revision,
    { entries: entries.map(({id, revision, text}) => ({id, revision, text})) });
export const readIndex = (id: string) => documentCall<MemoryIndex>(`${agentUrl(id)}/memory/index`);
export const writeIndex = (id: string, revision: string, before: string, after: string) =>
  documentCall<MemoryIndex>(`${agentUrl(id)}/memory/index`, "PUT", revision, { before, after });
export const readGlobal = () => documentCall<GlobalMemory>("/memory/document");
export const readVersion = (id: string) => documentCall<DocumentText & {id: string}>(`/memory/document?version_id=${encodeURIComponent(id)}`);
export const writeGlobal = (revision: string, content: string) => documentCall<DocumentText>("/memory/document", "PUT", revision, {content});
export const previewMemory = async (id: string) => {
  const result = await documentCall<MemoryPreview>(`${agentUrl(id)}/memory/preview`);
  if (result.agent_id !== id || result.simulation !== true) throw new ApiError("Invalid memory preview");
  return result;
};
