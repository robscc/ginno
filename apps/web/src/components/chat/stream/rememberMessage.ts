// rememberMessage — 聊天「记住」的纯逻辑（契约 docs/memory-p1/contract.md §4.3/§5/§6）。
//
// 分层：这里没有任何 React / DOM 依赖，状态机、错误映射、事件判定都在本文件，
// 由 Vitest 直接覆盖；RememberMessageActions.tsx 只负责把状态渲染出来。
//
// 客户端：唯一入口是 @/lib/api/memoryP1.ts 的共享客户端 captureFromMessage / getFactStatus /
// distillHistory（契约 §3.2），运行期按名字解析——运行时缺路由时按钮进入 unavailable 态而不是
// 编译失败；这里不复制任何 API 实现，也没有 window 级注入口。Vitest 替身经
// setRememberClientForTests 注入（仅测试）。

import type { CaptureRequest, CaptureResult, FactStatus, MemoryP1ErrorCode } from "@/lib/api/memoryP1";
import * as memoryP1 from "@/lib/api/memoryP1";

export type RememberRole = "user" | "assistant";

/** 契约 §3.2 里聊天用到的共享客户端函数 */
export interface RememberClient {
  captureFromMessage(agentId: string, body: CaptureRequest): Promise<CaptureResult>;
  getFactStatus?(agentId: string, opts?: { session_id?: string }): Promise<FactStatus>;
  /** 「立即分析当前会话」：POST …/memory/distill trigger=history */
  distillHistory?(agentId: string, sessionIds: string[], opts?: { request_id?: string }): Promise<import("@/lib/api/memoryP1").DistillResult>;
}

let testClient: RememberClient | null = null;

/** 仅测试用：注入替身客户端（生产代码不得调用） */
export function setRememberClientForTests(client: RememberClient | null): void {
  testClient = client;
}

/** 解析共享客户端：只认 memoryP1.ts 里真实存在的函数，缺 captureFromMessage 即 null */
export function resolveRememberClient(mod: Record<string, unknown> = memoryP1 as unknown as Record<string, unknown>): RememberClient | null {
  if (testClient) return testClient;
  const capture = mod.captureFromMessage;
  if (typeof capture !== "function") return null;
  const client: RememberClient = { captureFromMessage: capture as RememberClient["captureFromMessage"] };
  if (typeof mod.getFactStatus === "function") client.getFactStatus = mod.getFactStatus as NonNullable<RememberClient["getFactStatus"]>;
  if (typeof mod.distillHistory === "function") client.distillHistory = mod.distillHistory as NonNullable<RememberClient["distillHistory"]>;
  return client;
}

export function newRequestId(): string {
  const uuid = typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `rc_${uuid.replace(/-/g, "")}`;
}

/** 按钮为什么不可用；"" = 可用。顺序即判定顺序 */
export type RememberBlocker =
  | "" | "unavailable" | "no_agent" | "not_personal" | "memory_off" | "empty";

export interface RememberAvailabilityInput {
  hasClient: boolean;
  agentId: string | null | undefined;
  sessionType: string | undefined;
  memoryMode: string | undefined;
  text: string;
}

const NON_PERSONAL_SESSION_TYPES = new Set(["team", "team-member"]);

/** 个人会话判定（契约 §1：PERSONAL_SESSION_TYPES；团队/渠道一律不采集） */
export function rememberBlocker(input: RememberAvailabilityInput): RememberBlocker {
  if (input.sessionType && NON_PERSONAL_SESSION_TYPES.has(input.sessionType)) return "not_personal";
  if (!input.hasClient) return "unavailable";
  if (!input.agentId) return "no_agent";
  if (input.memoryMode === "off") return "memory_off";
  if (!input.text.trim()) return "empty";
  return "";
}

/** 实际采集模式（面板 FactStatus.policy；缺省 unknown）。只影响提示文案，不影响落点 */
export type RememberMode = "auto-save" | "review" | "off" | "unknown";

export function modeFromStatus(status: Partial<FactStatus> | null | undefined): RememberMode {
  const mode = (status as { policy?: { capture_mode?: string } } | null | undefined)?.policy?.capture_mode;
  return mode === "auto-save" || mode === "review" || mode === "off" ? mode : "unknown";
}

/** Hindsight 写入预判：契约 §4.3 末——选 Hindsight 前查 hindsight_write。
 *  面板状态里的路径是 FactStatus.policy(EffectivePolicy).policy(memory_policy).hindsight_write（契约 §3.1）。 */
export function hindsightWriteAllowed(status: Partial<FactStatus> | null | undefined, policy: { hindsight_write?: boolean } | null | undefined): boolean | null {
  const fromStatus = (status as { policy?: { policy?: { hindsight_write?: boolean } } } | null | undefined)?.policy?.policy?.hindsight_write;
  if (typeof fromStatus === "boolean") return fromStatus;
  if (typeof policy?.hindsight_write === "boolean") return policy.hindsight_write;
  return null;
}

export interface RememberPolicy {
  mode: RememberMode;
  /** null = 无法预判（状态与策略都拿不到） */
  hindsightWrite: boolean | null;
}

/** 面板状态优先（契约 §3.1 EffectivePolicy），缺 policy 时退回 agent 的 memory_policy */
export function derivePolicy(status: Partial<FactStatus> | null | undefined, agentPolicy: { hindsight_write?: boolean } | null | undefined): RememberPolicy {
  return { mode: modeFromStatus(status), hindsightWrite: hindsightWriteAllowed(status, agentPolicy) };
}

/** 选区 → excerpt：选区必须落在所选消息行内，否则忽略（服务端还会做子串校验 422） */
export function selectedExcerpt(row: ParentNode | null, selection: { toString(): string; anchorNode: Node | null; focusNode: Node | null; isCollapsed: boolean } | null): string | undefined {
  if (!row || !selection || selection.isCollapsed) return undefined;
  const anchor = selection.anchorNode;
  const focus = selection.focusNode;
  if (!anchor || !focus) return undefined;
  if (!row.contains(anchor) || !row.contains(focus)) return undefined;
  const text = selection.toString().replace(/\s+/g, " ").trim();
  if (!text) return undefined;
  return text.slice(0, 280);
}

/** Hindsight 方向：契约 §4.3——由客户端发送 `/remember <摘录>` 一次性用户消息，不新增直写旁路 */
export function rememberCommand(excerpt: string | undefined, messageText: string): string | null {
  const body = (excerpt ?? messageText).replace(/\s+/g, " ").trim().slice(0, 280);
  if (!body) return null;
  return `/remember ${body}`;
}

/** Hindsight 会话第一次点击先选落点；显式选了原生才带 native_confirm（契约红线 6） */
export function needsTargetChoice(memoryMode: string | undefined, nativeConfirm: boolean): boolean {
  return memoryMode === "hindsight" && !nativeConfirm;
}

/** 聊天「记住」请求体（契约 §4.3 CaptureRequest）：客户端不传正文，只传定位参数 */
export function buildCaptureBody(input: {
  sessionId: string; turnId: string; role: RememberRole; excerpt?: string; nativeConfirm: boolean; requestId: string;
}): CaptureRequest {
  return {
    session_id: input.sessionId,
    turn_id: input.turnId,
    role: input.role,
    ...(input.excerpt ? { excerpt: input.excerpt } : {}),
    ...(input.nativeConfirm ? { native_confirm: true } : {}),
    request_id: input.requestId,
  };
}

// ── 状态机 ──

export type RememberPhase =
  | "idle" | "busy"
  /** Hindsight 会话：等用户选落点（原生 / Hindsight） */
  | "choose"
  | "done"
  | "error";

export interface RememberFeedback {
  /** toast 文案 key（chat.remember.*） */
  key: string;
  count?: number;
  /** 是否附带「去设置」入口（先审 / 冲突 / 阻断） */
  settings: boolean;
}

export type RememberErrorKey =
  | "capture_off" | "memory_off" | "not_personal_session" | "identity_denied" | "session_not_found"
  | "turn_not_found" | "excerpt_mismatch" | "hindsight_write_denied" | "hindsight_unavailable"
  | "distill_in_progress" | "agent_not_found" | "hindsight_choose_target" | "empty_selection" | "network" | "other";

export interface RememberState {
  phase: RememberPhase;
  requestId: string | null;
  /** 自己这次请求对应的回合，用于内联「已记住」 */
  turnId: string | null;
  feedback: RememberFeedback | null;
  error: RememberErrorKey | null;
}

export const REMEMBER_IDLE: RememberState = { phase: "idle", requestId: null, turnId: null, feedback: null, error: null };

export interface RememberFeedbackInput {
  result: CaptureResult;
  /** 0 条 new 时才看它：模型没提取出东西 */
  mode: RememberMode;
}

/** HTTP 结果 → 用户反馈。toast 以 HTTP 结果为准（契约 §5），事件路径不弹 toast */
export function feedbackFor(input: RememberFeedbackInput): RememberFeedback {
  const { result } = input;
  if (result.target === "agent") return { key: "savedAgent", settings: false };
  if (result.target === "hindsight") return { key: "hindsightSent", settings: false };
  if (result.skipped === "model_unavailable") return { key: "analyzeFailed", settings: false };
  const proposals = result.proposals ?? [];
  const needsReview = proposals.filter((p) => p.kind === "conflict" || p.kind === "correction").length;
  const pending = proposals.filter((p) => p.kind === "new").length;
  if (needsReview > 0) return { key: "needConfirm", count: needsReview, settings: true };
  if (pending > 0) return { key: result.fallback ? "sentReviewFallback" : "sentReview", count: pending, settings: result.fallback };
  if (proposals.length > 0) return { key: "nothingNew", settings: false };
  return { key: "nothingExtracted", settings: input.mode !== "auto-save" };
}

/** 任意异常 → 稳定错误 key。兼容四种错误体形状（同一服务端在不同层会产出不同的包裹）：
 *  MemoryP1Error{code} · {body:{code}}（扁平体：server 把 dict detail 原样展开）·
 *  {body:{detail:{code}}}（标准 FastAPI / TestClient）· {detail:{code}}。 */
export function errorKeyOf(err: unknown): RememberErrorKey {
  const e = err as { code?: unknown; body?: { code?: unknown; detail?: { code?: unknown } }; detail?: { code?: unknown }; name?: unknown };
  const code = [e?.code, e?.body?.code, e?.body?.detail?.code, e?.detail?.code]
    .find((c) => typeof c === "string" && c in ERROR_KEYS);
  if (typeof code === "string") return code as RememberErrorKey;
  if (e?.name === "TypeError" || e?.name === "AbortError") return "network";
  return "other";
}

export const ERROR_KEYS: Record<string, true> = {
  capture_off: true, memory_off: true, not_personal_session: true, identity_denied: true, session_not_found: true,
  turn_not_found: true, excerpt_mismatch: true, hindsight_write_denied: true, hindsight_unavailable: true,
  distill_in_progress: true, agent_not_found: true, hindsight_choose_target: true, empty_selection: true,
};

export function reduceRemember(state: RememberState, action: RememberAction): RememberState {
  switch (action.type) {
    case "start":
      return { phase: "busy", requestId: action.requestId, turnId: action.turnId, feedback: null, error: null };
    case "choose":
      return { phase: "choose", requestId: action.requestId, turnId: action.turnId, feedback: null, error: null };
    case "cancelChoose":
      return REMEMBER_IDLE;
    case "succeeded":
      return { phase: "done", requestId: state.requestId, turnId: state.turnId, feedback: action.feedback, error: null };
    case "failed":
      return { phase: "error", requestId: state.requestId, turnId: state.turnId, feedback: null, error: action.error };
    case "reset":
      return REMEMBER_IDLE;
  }
}

export type RememberAction =
  | { type: "start"; requestId: string; turnId: string }
  | { type: "choose"; requestId: string; turnId: string }
  | { type: "cancelChoose" }
  | { type: "succeeded"; feedback: RememberFeedback }
  | { type: "failed"; error: RememberErrorKey }
  | { type: "reset" };

/** memory.changed 的 P1 扩展字段（契约 §5） */
export interface MemoryChangedDetail {
  agent_id?: string;
  draft?: boolean;
  action?: string;
  entry_id?: string | null;
  proposal_id?: string | null;
  session_id?: string | null;
  turn_id?: string | null;
  request_id?: string | null;
}

/** Background proposals have no originating chat request or target row. */
export function automaticReviewKey(ev: MemoryChangedDetail, agentId?: string | null): string | null {
  if (!agentId || ev.agent_id !== agentId || ev.action !== "propose" || !ev.draft ||
      ev.request_id || ev.turn_id || !ev.proposal_id) return null;
  return `memory-review:${agentId}:${ev.proposal_id}`;
}

/** 回合上的内联标记：已保存进记忆 / 已加入待审 */
export type RememberMark = { turnId: string; kind: "saved" | "pending" };

/**
 * 收到 memory.changed 要不要给回合打内联标记（「已记住」或「已加入待审」）：
 *  - 当前会话、有可定位的 turn_id、不是自己发的（自己的以 HTTP 结果为准）；
 *  - capture 且已落条目 → saved；capture 进了待审（提案）或 propose（自动提炼 / 别的窗口记住）
 *    → pending。自动变更通知不只处理 capture：只要能定位到本会话的具体回合就标记。
 * 永远不弹 toast（契约 §5）。
 */
export function markForEvent(ev: Partial<MemoryChangedDetail>, currentSessionId: string | null | undefined, ownRequestId: string | null): RememberMark | null {
  if (!currentSessionId || ev.session_id !== currentSessionId || !ev.turn_id) return null;
  if (isOwnRequest(ev.request_id)) return null;
  if (ownRequestId && ev.request_id && ev.request_id === ownRequestId) return null;
  if (ev.action === "capture" && ev.entry_id) return { turnId: ev.turn_id, kind: "saved" };
  if ((ev.action === "capture" || ev.action === "propose") && ev.proposal_id) return { turnId: ev.turn_id, kind: "pending" };
  return null;
}

/** 兼容旧名：只问「是否已保存」 */
export function shouldMarkRemembered(ev: Partial<MemoryChangedDetail>, currentSessionId: string | null | undefined, ownRequestId: string | null): string | null {
  const mark = markForEvent(ev, currentSessionId, ownRequestId);
  return mark?.kind === "saved" ? mark.turnId : null;
}

/** 「立即分析当前会话」请求体：trigger=history、只选当前会话（1 个有效回合也可提炼） */
export function buildAnalyzeSessionBody(sessionId: string, requestId: string) {
  return { trigger: "history" as const, session_ids: [sessionId], request_id: requestId };
}

export interface AnalyzeFeedback { key: "analyzeDone" | "analyzeNothing" | "analyzeFailed"; count: number; skippedSessions: number }

/** 立即分析结果 → 提示。被跳过的运行（模型不可用等）不算「分析完成」 */
export function analyzeFeedbackOf(result: { proposals?: Array<{ kind: string }>; skipped?: string; skipped_session_ids?: string[] }): AnalyzeFeedback {
  const proposals = result.proposals ?? [];
  const count = proposals.filter((p) => p.kind !== "duplicate").length;
  const skippedSessions = (result.skipped_session_ids ?? []).length;
  // 运行根本没完成（模型不可用 / 已有提炼在跑 / 没有可用回合）→ 不算「分析完成」；跑完但没提取出内容 → nothing
  if (count === 0 && result.skipped && result.skipped !== "nothing_extracted") return { key: "analyzeFailed", count: 0, skippedSessions };
  return count > 0 ? { key: "analyzeDone", count, skippedSessions } : { key: "analyzeNothing", count: 0, skippedSessions };
}

// 自己发出的 request_id：服务端会把自己的 capture 事件也广播回来，按它去重
const ownRequests = new Set<string>();
export function markOwnRequest(requestId: string): void {
  ownRequests.add(requestId);
  if (ownRequests.size > 200) ownRequests.delete(ownRequests.values().next().value as string);
}
export function isOwnRequest(requestId: string | null | undefined): boolean {
  return !!requestId && ownRequests.has(requestId);
}

/** 条目数不变地去重：Set 语义的回合表 */
export function addRememberedTurn(turns: ReadonlySet<string>, turnId: string): Set<string> {
  if (turns.has(turnId)) return turns as Set<string>;
  const next = new Set(turns);
  next.add(turnId);
  return next;
}

/** 回合定位键：用户行 id == turnId；助手行用所属回合的用户行 id（契约 §6） */
export function turnKeyOf(message: { id: string; turnId?: string | null; role: string }, userIdByTurn: ReadonlyMap<string, string>): string | null {
  if (message.role === "user") return message.turnId ?? message.id;
  return (message.turnId && userIdByTurn.get(message.turnId)) || message.turnId || null;
}

/** 从消息列表建 turnId → 用户行 id 映射（助手行的「记住」按钮按它回传 turn_id） */
export function buildUserIdByTurn(messages: ReadonlyArray<{ id: string; turnId?: string | null; role: string }>): Map<string, string> {
  const map = new Map<string, string>();
  for (const m of messages) {
    if (m.role === "user" && m.turnId && !map.has(m.turnId)) map.set(m.turnId, m.id);
  }
  return map;
}

/** 一条消息是否该出「记住」按钮：系统行 / 发送中 / 失败 / 直播中不出 */
export function canRememberMessage(message: { id: string; role: string; status?: string; failed?: boolean; error?: boolean | string }, liveId: string | null): boolean {
  if (message.role !== "user" && message.role !== "assistant") return false;
  if (message.status === "sending" || message.status === "failed") return false;
  if (message.failed || message.error) return false;
  if (liveId !== null && message.id === liveId) return false;
  return true;
}

export const SETTINGS_MEMORY_PATH = (agentId: string) => `/settings/agents/memory?agent=${encodeURIComponent(agentId)}`;

export type { MemoryP1ErrorCode };
