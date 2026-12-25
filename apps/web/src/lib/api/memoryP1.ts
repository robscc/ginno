/**
 * 智能体记忆 P0/P1 共享契约类型（docs/memory-p1/contract.md §3）。
 *
 * 本文件由契约基线提交，只放「类型 + 枚举常量 + 错误码」；panel 组在其后
 * 追加客户端函数（§3.2 清单），不要改动这里的既有声明——枚举值与
 * packages/runtime/src/ginno_runtime/memory/p1_contract.py 逐字对应，
 * 由 packages/runtime/tests/unit/test_memory_p1_contract.py 钉住。
 */

export const MEMORY_P1_CONTRACT_VERSION = 1;

/** 一条记忆是什么 */
export type FactKind = "fact" | "preference" | "constraint" | "decision" | "correction";
/** 此刻是否生效。删除不是状态——删除 = 服务端墓碑，条目不再返回 */
export type FactState = "effective" | "superseded" | "conflict" | "archived";
export type ProposalKind = "new" | "duplicate" | "conflict" | "correction";
export type ProposalStatus = "pending" | "accepted" | "rejected" | "merged" | "superseded";
export type ProposalAction = "accept" | "reject" | "merge" | "supersede";
/** automatic = 后台自动的统一标签（变更记录 / 事件用），区分「后台自动」与旧的手动提炼；提炼运行仍记具体触发 */
export type DistillTrigger = "chat" | "history" | "idle" | "archive" | "pool" | "automatic";
/** 实际采集模式（effective_policy.capture_mode）：策略 × 全局开关推导后的真实行为 */
export type CaptureMode = "off" | "review" | "auto-save";
/** 采集被压低/阻断的原因；"" = 无阻断。前四个 agent 级，后五个会话级 */
export type CaptureBlocker =
  | "" | "policy_capture_off" | "global_capture_off" | "write_target_review" | "global_auto_off" | "agent_archived"
  | "mode_hindsight" | "mode_off" | "team_session" | "identity_unverified" | "legacy_unbound";
/** 为什么没有进入提示词（注入清单 skipped.reason 与面板逐条原因共用） */
export type IneffectiveReason =
  | "superseded" | "conflict" | "archived" | "legacy_unparsed" | "budget"
  | "memory_off" | "not_injected_mode" | "policy_read_private_off" | "team_no_grant" | "identity_denied";
/** 变更记录动作 = 事件 memory.changed 的 reason */
export type ChangeAction =
  | "capture" | "propose" | "accept" | "reject" | "merge" | "supersede"
  | "edit" | "pin" | "archive" | "restore" | "delete" | "import_hindsight" | "distill"
  | "auto_saved" | "undo_auto_saved";

export const FACT_KINDS: readonly FactKind[] = ["fact", "preference", "constraint", "decision", "correction"];
export const PROPOSAL_ACTIONS: readonly ProposalAction[] = ["accept", "reject", "merge", "supersede"];
export const INEFFECTIVE_REASONS: readonly IneffectiveReason[] = [
  "superseded", "conflict", "archived", "legacy_unparsed", "budget",
  "memory_off", "not_injected_mode", "policy_read_private_off", "team_no_grant", "identity_denied",
];

/** 回源定位：session_id + turn_id 必有；message_id 是历史投影里的行 id（可缺省） */
export interface SourceRef {
  session_id: string;
  turn_id: string;
  message_id: string | null;
  role: "user" | "assistant";
  /** 原文片段（已过 sanitize，≤ 280 字），仅用于面板预览，不参与匹配 */
  excerpt: string;
}

/** 私有条目（在既有 MemoryEntry 之上加 P1 frontmatter；缺省值保证旧条目照常可读） */
export interface MemoryFact {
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
  legacy?: boolean;
  kind: FactKind;
  state: FactState;
  dedupe_key: string;
  sources: SourceRef[];
  /** 不生效的原因；生效时为 "" */
  reason: "" | "superseded" | "conflict" | "archived" | "legacy_unparsed";
  /** superseded/conflict/archived 时指向对方：entry:<id> | proposal:<id> */
  reason_ref: string | null;
  archived_at: number | null;
  last_used: number | null;
}

export interface Proposal {
  id: string;
  agent_id: string;
  kind: ProposalKind;
  fact_kind: FactKind;
  /** 审核通过后写入的条目正文（可编辑） */
  text: string;
  status: ProposalStatus;
  trigger: DistillTrigger;
  confidence: number;
  sources: SourceRef[];
  /** duplicate/conflict/correction 指向的现存条目 */
  related_entry_ids: string[];
  base_revision: number;
  created_at: number;
  resolved_at: number | null;
  /** 生成该提案的提炼运行 id（同一 idempotency_key 重跑返回同一批） */
  run_id: string;
}

export interface ChangeRecord {
  target?: "entry" | "index" | "share";
  before?: string | [string, string] | null;
  after?: string | [string, string] | null;
  id: string;
  agent_id: string;
  at: number;
  action: ChangeAction;
  entry_id: string | null;
  proposal_id: string | null;
  session_id: string | null;
  /** 文本摘要（≤ 120 字），面板「变更记录」列表用 */
  detail: string;
  /** 发起方传的请求 id；同 request_id + action 只记一条（并发幂等） */
  request_id: string | null;
  /** auto_saved / undo_auto_saved 恒为 "automatic"（后台自动）；其余为 ""。
   *  一条 auto_saved 记录 = 一个落库条目（撤销以条目为单位），saved_count 恒为 1、pending_count 恒为 0 */
  trigger?: DistillTrigger | "";
  /** 后台自动所属的提炼运行 id；其余为 "" */
  run_id?: string;
  /** auto_saved：这条记录落库的那一个条目；undo_auto_saved：被删除的条目（纠正还原时为空） */
  entry_ids?: string[];
  /** auto_saved：落库条数（恒 1）/ 留在待审的条数（恒 0；整批待审数由事件带） */
  saved_count?: number;
  pending_count?: number;
  /** undo_auto_saved：被撤销的那条 auto_saved 记录 id */
  undo_of?: string | null;
}

export interface FactStatus {
  ok: true;
  agent_id: string;
  revision: number;
  counts: {
    effective: number;
    by_kind: Record<FactKind, number>;
    superseded: number;
    conflict: number;
    archived: number;
    pending_proposals: number;
    pool_entries: number;
  };
  /** 本次（或上一次）未进入提示词的原因计数，0 也出现 */
  reasons: Array<{ reason: IneffectiveReason; count: number }>;
  last_distilled_at: number | null;
  last_distill_trigger: DistillTrigger | null;
  idle: {
    enabled: boolean;
    minutes: number;
    due: boolean;
    last_activity_at: number | null;
    due_at: number | null;
    /** 不提炼的原因：disabled | not_due | running | pool_too_small | distill_in_progress | draft_pending */
    blocked: "" | "disabled" | "not_due" | "running" | "pool_too_small" | "distill_in_progress" | "draft_pending";
    /** 采集模式为 off 或全局自动提炼关闭：空闲提炼按 disabled 处理（服务端推导） */
    auto_off?: boolean;
  };
  /** 实际采集模式与阻断原因（auto 组 effective_policy 推导，core 不自行推导） */
  policy: EffectivePolicy;
  hindsight: {
    /** 本会话默认项目的 Hindsight 项目库边界说明：原生私有条目不自动写入 */
    auto_write: false;
    state: "connected" | "missing" | "unavailable" | "invalid_config";
    bank: string | null;
  };
  contract: {
    version: number;
    fact_kinds: FactKind[];
    fact_states: FactState[];
    proposal_kinds: ProposalKind[];
    proposal_actions: ProposalAction[];
    triggers: DistillTrigger[];
    /** P1 提炼运行里属于后台自动的触发：idle / archive（pool 是手动提炼） */
    auto_triggers: DistillTrigger[];
    ineffective_reasons: IneffectiveReason[];
    change_actions: ChangeAction[];
    limits: {
      max_sources_per_entry: number;
      max_history_sessions_per_run: number;
      max_history_turns_per_session: number;
      min_auto_samples: number;
    };
  };
}

export interface MemoryP1Config {
  version: number;
  /** 空闲自动提炼（默认关）。只产待审提案，永不直接生效 */
  idle_distill: boolean;
  /** 5..1440 分钟 */
  idle_minutes: number;
  /** 0 = 不自动归档；否则生效条目超过 N 天未更新自动归档 */
  archive_after_days: number;
  /** 会话归档触发提炼（默认关）。开启只处理「启用之后」新归档的会话，且只产待审提案 */
  archive_distill: boolean;
  /** 自动提炼提取的类别 */
  auto_kinds: FactKind[];
}

/** 设置页「从本人历史提炼」里可选的会话 */
export interface HistorySession {
  session_id: string;
  title: string;
  project_slug: string;
  updated: number;
  /** 有 id 的用户消息数；null = 本页未统计（调度路径 / 分页中间态不读 checkpoint） */
  turns: number | null;
  archived: boolean;
  memory_mode: "native" | "hindsight" | "off";
  /** 会话级阻断："" = 可提炼；其余不可选入历史提炼并给出原因 */
  capture_blocker: "" | "mode_hindsight" | "mode_off" | "identity_unverified";
}

/** 面板「实际采集模式」的唯一来源：服务端 effective_policy */
export interface EffectivePolicy {
  capture_mode: CaptureMode;
  blocker: CaptureBlocker;
  /** 服务端给的中文一句话 */
  reason: string;
  policy: { capture: "auto" | "review" | "auto-save" | "off"; write_target: "agent" | "review"; hindsight_write: boolean };
  global_capture: boolean;
  auto_distill_pool: boolean;
  pool_threshold: number;
}

/** 一个回合 = 一条用户消息 + 同 turn 的助手回复（工具消息不进提炼） */
export interface HistoryTurn {
  turn_id: string;
  user_message_id: string | null;
  user_text: string;
  assistant_text: string;
  at: number;
}

/** 聊天里点「记住」的请求；text 由服务端按 turn_id 从历史重读，客户端不传正文 */
export interface CaptureRequest {
  session_id: string;
  turn_id: string;
  /** user = 记住我说的这句；assistant = 记住助手的这段回答 */
  role: "user" | "assistant";
  /** 可选：只记选中片段——必须是该回合原文的子串，否则 422 excerpt_mismatch */
  excerpt?: string;
  /** 可选：hindsight 会话里显式选择「存入原生私有记忆」须带 true */
  native_confirm?: boolean;
  /** 回显到 memory.changed 事件，发起方据此不重复弹提示 */
  request_id?: string;
}

export type CaptureResult =
  | { ok: true; target: "agent"; entry: MemoryFact; request_id: string | null; reused?: boolean }
  | { ok: true; target: "review"; skipped?: DistillResult["skipped"]; proposals: Proposal[]; fallback: boolean; request_id: string | null }
  | { ok: true; target: "hindsight"; bank: string; request_id: string | null };

export interface DistillResult {
  ok: true;
  run_id: string;
  trigger: DistillTrigger;
  /** 提炼输入的样本数 */
  samples: number;
  proposals: Proposal[];
  /** 模型不可用/返回空时 true：没有提案产生，池与历史都未改动 */
  skipped: "" | "model_unavailable" | "nothing_extracted" | "too_few_samples" | "distill_in_progress";
  /** 同 idempotency_key 重跑命中已有运行时 true，proposals 为那次的结果 */
  reused: boolean;
  /** 所选会话里因会话记忆 off / Hindsight / 读不出而被跳过的（不进提炼，照实报告） */
  skipped_session_ids?: string[];
}

/** 所有新端点的错误体：{code, message, ...extra}（沿用 agent_memory.py 的形状） */
export interface MemoryP1ErrorBody {
  code: MemoryP1ErrorCode;
  message: string;
  current_revision?: number;
  retryable?: boolean;
  /** hindsight_choose_target：可去的方向 */
  targets?: Array<"native" | "hindsight">;
  ids?: string[];
}

export type MemoryP1ErrorCode =
  | "agent_not_found" | "session_not_found" | "turn_not_found" | "entry_not_found" | "proposal_not_found"
  | "invalid_if_match" | "confirm_required" | "content_required" | "excerpt_mismatch"
  | "invalid_text" | "empty_selection" | "too_many_sessions" | "invalid_config" | "invalid_action"
  | "capture_off" | "memory_off" | "not_personal_session" | "identity_denied"
  | "hindsight_choose_target" | "hindsight_write_denied" | "hindsight_unavailable"
  | "idle_distill_disabled" | "distill_in_progress" | "nothing_to_distill"
  | "revision_conflict" | "memory_changed" | "entry_deleted" | "change_not_found";

// ============================================================================
// §3.2 客户端函数（panel 组追加）。请求走 lib/api 既有封装（BASE + X-Ginno-Language），
// 非 2xx 统一抛 MemoryP1Error{status, code, body}——调用方按 code 分支，不解析字符串。
// ============================================================================

import { BASE, H, jsonStrict } from "./core";
import type { MemoryEntry } from "./agentMemory";

/** http_error = 非 JSON / 无 code 的错误体（网络层失败 status 为 0） */
export type MemoryP1ClientCode = MemoryP1ErrorCode | "http_error";
export type MemoryP1ClientErrorBody = Partial<Omit<MemoryP1ErrorBody, "code">> & { code?: MemoryP1ClientCode };

export class MemoryP1Error extends Error {
  readonly status: number;
  readonly code: MemoryP1ClientCode;
  /** 解包后的错误体（FastAPI 的 detail；无 detail 时为整个 body） */
  readonly body: MemoryP1ClientErrorBody;
  constructor(status: number, code: MemoryP1ClientCode, body: MemoryP1ClientErrorBody, message: string) {
    super(message);
    this.name = "MemoryP1Error";
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

const agentUrl = (agentId: string) => `/agents/${encodeURIComponent(agentId)}`;

/** 解包错误体：{detail:{code,message}} → {code,message,...}；无 detail 取整个 body。 */
export function unpackErrorBody(raw: unknown): MemoryP1ClientErrorBody {
  const body = (raw ?? {}) as { detail?: unknown } & Record<string, unknown>;
  if (typeof body.detail === "string") return { code: "http_error", message: body.detail };
  const d = (typeof body.detail === "object" && body.detail !== null ? body.detail : body) as Partial<MemoryP1ErrorBody>;
  const code = typeof d.code === "string" ? d.code : "http_error";
  return { ...d, code: code as MemoryP1ClientCode };
}

async function p1<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = { ...(init.body ? H : {}), ...(init.headers ?? {}) };
  try {
    return await jsonStrict<T>(`${BASE}${url}`, { ...init, headers });
  } catch (err) {
    const e = err as Error & { ginnoStatus?: number; cause?: unknown };
    const body = unpackErrorBody(e.cause);
    throw new MemoryP1Error(e.ginnoStatus ?? 0, body.code ?? "http_error", body, e.message || "request failed");
  }
}

export function captureFromMessage(agentId: string, body: CaptureRequest): Promise<CaptureResult> {
  return p1<CaptureResult>(`${agentUrl(agentId)}/memory/capture`, { method: "POST", body: JSON.stringify(body) });
}

export function getFactStatus(agentId: string, opts?: { session_id?: string }): Promise<FactStatus> {
  const q = opts?.session_id ? `?session_id=${encodeURIComponent(opts.session_id)}` : "";
  return p1<{ ok: true; status: FactStatus }>(`${agentUrl(agentId)}/memory/status${q}`).then((r) => r.status);
}

export function listProposals(agentId: string, status?: ProposalStatus) {
  const q = status ? `?status=${encodeURIComponent(status)}` : "";
  return p1<{ ok: true; proposals: Proposal[]; pending: number }>(`${agentUrl(agentId)}/memory/proposals${q}`);
}

export interface ReviewResult { ok: true; proposal: Proposal; entry: MemoryFact | null; superseded_ids: string[]; revision: number }

export function reviewProposal(
  agentId: string, proposalId: string, action: ProposalAction,
  body: { text?: string; merge_into?: string; force?: boolean; request_id?: string } = {},
): Promise<ReviewResult> {
  return p1<ReviewResult>(`${agentUrl(agentId)}/memory/proposals/${encodeURIComponent(proposalId)}/review`,
    { method: "POST", body: JSON.stringify({ action, ...body }) });
}

export function listChanges(agentId: string, opts?: { limit?: number; before_id?: string }) {
  const sp = new URLSearchParams();
  if (opts?.limit !== undefined) sp.set("limit", String(opts.limit));
  if (opts?.before_id) sp.set("before_id", opts.before_id);
  const q = sp.toString() ? `?${sp}` : "";
  return p1<{ ok: true; changes: ChangeRecord[]; has_more: boolean }>(`${agentUrl(agentId)}/memory/changes${q}`);
}

export function listHistorySessions(agentId: string, opts?: { project_slug?: string; include_archived?: boolean }) {
  const sp = new URLSearchParams();
  if (opts?.project_slug) sp.set("project_slug", opts.project_slug);
  if (opts?.include_archived !== undefined) sp.set("include_archived", String(opts.include_archived));
  const q = sp.toString() ? `?${sp}` : "";
  return p1<{ ok: true; sessions: HistorySession[] }>(`${agentUrl(agentId)}/memory/history/sessions${q}`).then((r) => r.sessions);
}

export interface HistorySessionPage { sessions: HistorySession[]; has_more: boolean; offset: number }

/** 本人历史会话的一页（``limit`` ≤ 200，``offset`` 翻页；按 updated 倒序，翻页不重不漏）。 */
export function listHistorySessionsPage(agentId: string, opts?: { project_slug?: string; include_archived?: boolean; limit?: number; offset?: number }) {
  const sp = new URLSearchParams();
  if (opts?.project_slug) sp.set("project_slug", opts.project_slug);
  if (opts?.include_archived !== undefined) sp.set("include_archived", String(opts.include_archived));
  if (opts?.limit !== undefined) sp.set("limit", String(opts.limit));
  if (opts?.offset) sp.set("offset", String(opts.offset));
  const q = sp.toString() ? `?${sp}` : "";
  return p1<{ ok: true; sessions: HistorySession[]; has_more: boolean; offset: number }>(`${agentUrl(agentId)}/memory/history/sessions${q}`)
    .then((r) => ({ sessions: r.sessions, has_more: r.has_more, offset: r.offset }));
}

export function getSessionTurns(agentId: string, sessionId: string) {
  return p1<{ ok: true; turns: HistoryTurn[] }>(`${agentUrl(agentId)}/memory/history/sessions/${encodeURIComponent(sessionId)}/turns`).then((r) => r.turns);
}

export function distillHistory(agentId: string, sessionIds: string[], opts?: { kinds?: FactKind[]; request_id?: string }) {
  return p1<DistillResult>(`${agentUrl(agentId)}/memory/distill`, {
    method: "POST",
    body: JSON.stringify({ trigger: "history", session_ids: sessionIds, kinds: opts?.kinds, request_id: opts?.request_id }),
  });
}

export function distillPool(agentId: string) {
  return p1<DistillResult>(`${agentUrl(agentId)}/memory/distill`, { method: "POST", body: JSON.stringify({ trigger: "pool" }) });
}

export function getP1Config(agentId: string) {
  return p1<{ ok: true; config: MemoryP1Config }>(`${agentUrl(agentId)}/memory/config`).then((r) => r.config);
}

/** PUT 带 If-Match: "<version>"；version 不一致 → 412 revision_conflict（带 current_revision） */
export function saveP1Config(agentId: string, patch: Partial<MemoryP1Config>, expectedVersion?: number) {
  const headers: Record<string, string> = expectedVersion !== undefined ? { "If-Match": `"${expectedVersion}"` } : {};
  return p1<{ ok: true; config: MemoryP1Config }>(`${agentUrl(agentId)}/memory/config`, { method: "PUT", headers, body: JSON.stringify(patch) })
    .then((r) => r.config);
}

export function importHindsight(agentId: string, body: { session_id: string; bank?: string; confirm: true }) {
  return p1<{ ok: true; proposals: Proposal[]; bank: string }>(`${agentUrl(agentId)}/memory/hindsight/import`, { method: "POST", body: JSON.stringify(body) });
}

export interface UndoAutoSavedResult {
  ok: true;
  /** 这次撤销写下的 undo_auto_saved 变更记录 id（reused 时为 null） */
  change_id: string | null;
  /** 被撤销的那条 auto_saved 记录 id */
  undo_of: string;
  /** 自动保存的撤销：已删除（墓碑）的条目 */
  removed: string[];
  /** 自动纠正的撤销：正文已还原为旧版本的条目 */
  restored: string[];
  /** 兼容字段：服务端总是 []（条目被改过时整个请求 409 memory_changed，不会部分撤销） */
  skipped: string[];
  /** deleted / restored；同 request_id 重放或已被撤销过 → reused=true、action="none"，没有第二次写入 */
  reused: boolean;
  action: "deleted" | "restored" | "none";
  /** restored 时的条目（撤销纠正后回到旧版本的正文）；deleted / reused 时为 null */
  entry: MemoryFact | null;
}

/** 撤销一次自动保存 / 自动纠正（全自动唯一的撤销入口）。``request_id`` 是幂等键（调用方生成，可省略）；
 *  条目在自动落库后被改过 → 409 memory_changed（不覆盖用户改动）；不是 auto_saved 记录 → 404 / 422 */
export function undoAutoSaved(agentId: string, changeId: string, requestId?: string): Promise<UndoAutoSavedResult> {
  return p1<UndoAutoSavedResult>(`${agentUrl(agentId)}/memory/changes/${encodeURIComponent(changeId)}/undo`,
    { method: "POST", body: JSON.stringify(requestId ? { request_id: requestId } : {}) });
}

export function getEntrySources(agentId: string, entryId: string) {
  return p1<{ ok: true; entry_id: string; sources: SourceRef[] }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}/sources`).then((r) => r.sources);
}

export function setFactState(agentId: string, entryId: string, state: "archived" | "effective", revision?: number) {
  const headers: Record<string, string> = revision !== undefined ? { "If-Match": `"${revision}"` } : {};
  return p1<{ ok: true; entry: MemoryFact }>(`${agentUrl(agentId)}/memories/${encodeURIComponent(entryId)}/${state === "archived" ? "archive" : "restore"}`,
    { method: "POST", headers }).then((r) => r.entry);
}

/** 既有 GET …/memories 列表里的条目；api 组若在行上附带 P1 字段则可直接读，缺省走 factOfEntry */
export type MemoryEntryP1 = MemoryEntry & Partial<Pick<MemoryFact, "kind" | "state" | "reason" | "reason_ref" | "sources">>;

/** 与 core `fact_of` 同一规则：没有侧车记录的非 legacy 条目 = kind:"fact", state:"effective" */
export function factOfEntry(entry: MemoryEntryP1): MemoryFact {
  return {
    ...entry,
    kind: entry.kind ?? "fact",
    state: entry.state ?? "effective",
    dedupe_key: "",
    sources: entry.sources ?? [],
    reason: entry.reason ?? "",
    reason_ref: entry.reason_ref ?? null,
    archived_at: null,
    last_used: null,
  };
}

/** 回源定位（§6）：message_id 优先，退化用 turn_id 当用户行 id；由 chat 组监听 ginno:open-session 完成滚动高亮 */
export function locateSource(ref: SourceRef): void {
  const target = ref.message_id || ref.turn_id;
  window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id: ref.session_id, messageId: target } }));
}
