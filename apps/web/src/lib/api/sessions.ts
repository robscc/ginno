/**
 * Session lifecycle, usage, goal, session files, plan orchestration
 * (WS uplink frames + plan confirm/cancel) and AgentTeam.
 *
 * Split out of lib/runtime.ts, which re-exports every name unchanged.
 */
import { BASE, H, json, jsonStrict } from "./core";
import { currentLocale } from "../../i18n/provider";
import { isDoctorReport, type DoctorReport } from "../doctor";
import type { Goal, GoalStatus, ServiceTier, SessionMeta, SessionUsage } from "../types";

// ---- sessions ----
export async function listSessions(project_slug = "default") {
  return json<SessionMeta[]>(`${BASE}/sessions?project_slug=${project_slug}`);
}

/** P1-3 server-side search: title/id substring + pagination. Archived
 *  sessions stay searchable on purpose. */
export async function searchSessions(q: string, opts?: { limit?: number; offset?: number; project_slug?: string }) {
  const p = new URLSearchParams();
  p.set("q", q);
  if (opts?.limit != null) p.set("limit", String(opts.limit));
  if (opts?.offset != null) p.set("offset", String(opts.offset));
  if (opts?.project_slug) p.set("project_slug", opts.project_slug);
  return json<{ ok: boolean; total: number; limit: number; offset: number; sessions: SessionMeta[] }>(
    `${BASE}/sessions/search?${p.toString()}`,
  );
}

/** P1-4 batch archive / unarchive / delete. Delete skips referenced sessions
 *  and reports them in ``skipped`` instead of breaking teams/runs. */
export async function bulkSessions(action: "archive" | "unarchive" | "delete", ids: string[]) {
  return json<{ ok: boolean; done: string[]; skipped: Array<{ id: string; reason: string; references?: string[] }> }>(
    `${BASE}/sessions/bulk`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, ids }),
    },
  );
}

/** 清除某父会话下已结束的子会话（subagent / delegation 终态）。服务端做终态、
 *  后代存活与引用的二次校验；`skipped[].reason` ∈ not_terminal |
 *  has_live_children | referenced | not_child | not_found | delete_failed。 */
export interface SubsessionSkip {
  id: string;
  reason: string;
  status?: string;
  references?: string[];
  live_children?: string[];
  error?: string;
}

export interface ClearSubsessionsResult {
  ok: boolean;
  cleared: string[];
  skipped: SubsessionSkip[];
  kept_running: number;
  error?: string;
}

export async function clearSubsessions(parentId: string, ids?: string[]) {
  return json<ClearSubsessionsResult>(`${BASE}/sessions/${parentId}/subsessions/clear`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(ids === undefined ? {} : { ids }),
  });
}

export interface SearchMessageHit {
  session_id: string;
  message_id: string;
  role: string;
  snippet: string;
  session_title: string;
  archived: boolean;
}

/** V2 P0-1/P0-2 unified search: title hits + message-content hits.
 *  ``scope`` = all | sessions | messages | archived. */
export async function searchAll(q: string, opts?: { scope?: "all" | "sessions" | "messages" | "archived"; limit?: number; project_slug?: string }) {
  const p = new URLSearchParams();
  p.set("q", q);
  if (opts?.scope) p.set("scope", opts.scope);
  if (opts?.limit != null) p.set("limit", String(opts.limit));
  if (opts?.project_slug) p.set("project_slug", opts.project_slug);
  return json<{
    ok: boolean;
    q: string;
    scope: string;
    index: { indexing: boolean; last_build: number | null; indexed: number };
    sessions: SessionMeta[];
    messages: SearchMessageHit[];
  }>(`${BASE}/search?${p.toString()}`);
}

/** V2 P1-3: direct download URLs (the browser follows them). */
export function exportSessionUrl(id: string) {
  return `${BASE}/export/session/${encodeURIComponent(id)}?format=md`;
}
export async function exportProject(project_slug = "default") {
  return json<{ ok?: boolean; error?: string }>(`${BASE}/export/project`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project_slug }),
  });
}

export interface SessionSuggestion {
  id: string;
  severity: "high" | "medium" | "low";
  title: string;
  detail: string;
  action: { type: string; [k: string]: unknown };
}

/** V2 P2-1: execution-derived, actionable tips (never for automation). */
export async function getSuggestions(session_id: string) {
  return json<{ ok: boolean; excluded?: string; suggestions: SessionSuggestion[] }>(
    `${BASE}/sessions/${encodeURIComponent(session_id)}/suggestions`,
  );
}

/** V2 P1-2: distil a session into a skill or a KB card. */
export async function distillSession(session_id: string, kind: "skill" | "kb" | "workflow") {
  return json<{ ok: boolean; kind?: string; name?: string; path?: string; page?: string; vault_id?: string; reused?: boolean; hint?: string; error?: string; detail?: { error?: string } }>(
    `${BASE}/sessions/${encodeURIComponent(session_id)}/distill`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind }),
    },
  );
}

export interface TeamSpec {
  name: string;
  charter_md: string;
  members: Array<{ agent_id: string; display_name: string; role: "leader" | "member"; instructions: string }>;
  first_task: string;
}

/** V2 P2-2: prompt → editable TeamSpec (no side effects). */
export async function generateTeam(prompt: string, project_slug = "default") {
  return json<{ ok: boolean; spec?: TeamSpec; detail?: { error?: string; raw?: string } }>(
    `${BASE}/teams/generate`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt, project_slug }),
    },
  );
}

/** V2 P2-2: create team + members + charter from a (edited) spec. */
export async function createTeamFromSpec(spec: TeamSpec & { project_slug?: string; workspace?: string }) {
  return json<{ ok: boolean; team?: unknown; member_errors?: string[]; first_task_delivered?: boolean; detail?: { error?: string } }>(
    `${BASE}/teams/from_spec`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(spec),
    },
  );
}

export interface DiagnosticsIssue {
  id: string;
  severity: "high" | "medium" | "low" | "info";
  count?: number;
  detail?: string;
  /** 可修复标记（2026-11-04）：目前仅 shell-equals；诊断面板据此显示修复按钮。 */
  fix?: string;
}

export interface DiagnosticsReport {
  ok: boolean;
  generated_at: number;
  warnings: number;
  issues: DiagnosticsIssue[];
  sections: {
    data: { issues: DiagnosticsIssue[] };
    shell: { issues: DiagnosticsIssue[] };
    web: { issues: DiagnosticsIssue[] };
    tasks: {
      total: number; ok: number; failed: number; caught_up: number;
      latest_failure: { run_id: string; task: string; error: string; hint?: string; kind?: string } | null;
      issues: DiagnosticsIssue[];
    };
    runtime: {
      frozen: boolean; runtime_stale: boolean; uptime_s: number; loaded_sessions: number;
      issues: DiagnosticsIssue[];
    };
    contracts: { missing_routes: string[]; issues: DiagnosticsIssue[] };
  };
}

/** P4-1 built-in self-check (read-only). */
export async function getDiagnostics() {
  return json<DiagnosticsReport>(`${BASE}/diagnostics`);
}

/** Config Doctor（配置健康检查）：GET /api/doctor，五面检查（契约见 lib/doctor.ts）。
 *  与 json() 不同——端点可能尚未部署（旧 runtime 404）或返回非契约体，这里
 *  显式感知：status 非 2xx / 网络断 / 形状不对一律 kind:"unavailable"，组件
 *  显示「引擎不可用（需升级 runtime）」降级文案而不是白屏。 */
export type DoctorResult =
  | { kind: "ok"; report: DoctorReport }
  | { kind: "unavailable"; reason: "http" | "network" | "shape" };

export async function getDoctor(): Promise<DoctorResult> {
  try {
    const r = await fetch(`${BASE}/doctor`, {
      headers: { "X-Ginno-Language": currentLocale() },
    });
    if (!r.ok) return { kind: "unavailable", reason: "http" };
    const v: unknown = await r.json().catch(() => null);
    if (!isDoctorReport(v)) return { kind: "unavailable", reason: "shape" };
    return { kind: "ok", report: v };
  } catch {
    return { kind: "unavailable", reason: "network" };
  }
}

/** web_search 一键修复（2026-11-15）：前端先 newSession 建会话，再带 session_id
 * 调本端点触发系统提供的 SearXNG 安装 turn，随后跳回聊天视图观看。 */
export async function fixWebSearchSearxng(sessionId: string) {
  return json<{ ok: boolean; session_id?: string; error?: string }>(
    `${BASE}/diagnostics/fix/web-search-searxng`,
    { method: "POST", headers: H, body: JSON.stringify({ session_id: sessionId }) },
  );
}

/** 会话已读上报（服务端收件箱语义，session_unread）：前端「正在看」成立时
 * 调用——turn 在眼前跑完/点开会话/窗口回到前台。fire-and-forget，幂等。 */
export async function markSessionSeen(session_id: string) {
  return json<{ ok: boolean }>(
    `${BASE}/sessions/${encodeURIComponent(session_id)}/seen`,
    { method: "POST" },
  );
}

/** 手动「标为未读」（session 行右键/扇形菜单入口）：置 forced_unread，
 * 打开会话即随 seen 清除——与 IM 同语义。 */
export async function markSessionUnread(session_id: string) {
  return json<{ ok: boolean }>(
    `${BASE}/sessions/${encodeURIComponent(session_id)}/unread`,
    { method: "POST" },
  );
}

/** Fork 会话（侧栏扇形菜单入口；/fork 命令的 REST 面）。返回新会话 id；
 * busy（turn 在跑）/existing（已有副本）等语义由端点字段表达。 */
export async function forkSession(session_id: string) {
  return json<{
    ok: boolean;
    new_id?: string;
    copied?: number;
    existing?: boolean;
    /** P03-04：源会话回合进行中，副本只含完整回合（边界 checkpoint）。 */
    partial?: boolean;
    error?: string;
  }>(`${BASE}/sessions/${encodeURIComponent(session_id)}/fork`, { method: "POST" });
}

export function getSession(id: string) {
  return jsonStrict<SessionMeta>(`${BASE}/sessions/${encodeURIComponent(id)}`, { cache: "no-store" });
}

export async function createSession(req: {
  memory_mode?: SessionMeta["memory_mode"];
  project_slug?: string;
  workspace: string;
  agent_id?: string;
  title?: string;
  icon?: string;
  provider?: string;
  model?: string;
  /** 思考档位（thinking-effort-design §2）："auto"/缺省走 agent 默认链。 */
  thinking_effort?: string;
  reasoning_mode?: SessionMeta["reasoning_mode"];
  service_tier?: ServiceTier;
  workflow_id?: string;
  // 出生即挂载(home-mount-picker-design.md §3)——后端 CreateSessionRequest 原生支持
  context_folders?: string[];
  primary_folder?: string | null;
  // "quick" marks floating quick-chat sessions (floating-window-design.md §1.1)
  type?: string;
  /** 远端会话（remote-session-design.md R1/R3）：挂 peer slug → 整个会话
   *  在该远端 ginno 节点执行，本地只是显示层。缺省/null = 本地。 */
  remote_peer?: string;
  /** 创建幂等键（P02-02）：同键重试返回同一会话，不再建第二个。 */
  create_key?: string;
}): Promise<
    | (SessionMeta & { ok?: boolean; error?: string; code?: string })
    | (Partial<SessionMeta> & { ok: false; error: string; code?: string })
  > {
  try {
    return await jsonStrict<SessionMeta>(`${BASE}/sessions`, {
      method: "POST",
      headers: H,
      body: JSON.stringify({ project_slug: "default", ...req }),
    });
  } catch (e) {
    // 非 2xx（422 目标失效 / 409 幂等键冲突…）归一成 {ok:false, error, code}：原先
    // 宽松版把 FastAPI 错误体原样返回，调用方既拿不到可读原因也分不清结局。
    // 网络层异常（fetch 自己抛的，没有 ginnoStatus）继续上抛，走「连不上运行时」。
    const err = e as Error & { ginnoStatus?: number };
    if (err.ginnoStatus === undefined) throw e;
    const detail = (err.cause ?? null) as { code?: string; error?: string } | null;
    return { ok: false, error: err.message, code: detail?.code ?? detail?.error };
  }
}

export async function patchSession(id: string, patch: Partial<SessionMeta> & { expected_provider?: string; expected_model?: string }) {
  return json<{ ok: boolean; session: SessionMeta | null; error?: string; code?: string }>(`${BASE}/sessions/${id}`, {
    method: "PATCH",
    headers: H,
    body: JSON.stringify(patch),
  });
}

/** Session label/icon（session-label-icon-design.md §1）：PUT 全量覆盖
 *  icon/labels（null/[] 即清除）。icon ∈ 8 受控枚举。 */
export async function setSessionTags(id: string, icon: string | null, labels: string[]) {
  return json<{ ok: boolean; session: SessionMeta | null; error?: string }>(
    `${BASE}/sessions/${id}/tags`,
    {
      method: "PUT",
      headers: H,
      body: JSON.stringify({ icon, labels }),
    },
  );
}

export async function deleteSession(id: string, cascade = false) {
  // cascade=1（subagent-design.md §5.8）：删除父会话时由后端沿 parent_session_id
  // 级联删除全部后代（先协作式停止运行中的，再删 checkpoint）。前端只负责传参，
  // 后代清点仅用于确认文案与乐观移除。
  // 409 不抛错（core.json 不看 HTTP status）：被引用拒绝时 body 带
  // ok:false + references，由调用方回报给用户。
  return json<{
    ok: boolean;
    removed?: boolean;
    error?: string;
    references?: string[];
  }>(`${BASE}/sessions/${id}${cascade ? "?cascade=1" : ""}`, {
    method: "DELETE",
  });
}

type HistoryMessage<Role extends string> = {
  id?: string;
  role: Role;
  agentId?: string | null;
  blocks: any[];
  turnId?: string;
  teamReply?: import("../types").TeamReplyMeta | null;
};

export interface HistoryResult<Role extends string = "user" | "assistant" | "system"> {
  ok: boolean;
  messages: HistoryMessage<Role>[];
  context_activity?: import("../contextActivity").ContextActivity[];
  tool_disclosure?: import("../contextActivity").ToolDisclosureStatus;
  last_error?: {
    turn_id?: string; message?: string;
    i18n_key?: string; params?: Record<string, string | number>;
  } | null;
}

export type HistoryTarget = { id: string; block: number | null };

export interface HistoryPage {
  mode: "replace" | "prepend" | "refresh" | "locate";
  tail: string | null;
  before: string | null;
  coverage: string | null;
  revision: string;
  notice: HistoryResult["messages"][number] | null;
  target: HistoryTarget | null;
}

export async function getSessionHistory(id: string) {
  return json<HistoryResult<"user" | "assistant">>(
    `${BASE}/sessions/${id}/history`,
  );
}

export type HistoryIndex = HistoryResult & { revision: string };

export function getSessionHistoryIndex(id: string, revision?: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ index: "true" });
  if (revision !== undefined) query.set("revision", revision);
  return jsonStrict<HistoryIndex | { ok: true; revision: string; unchanged: true }>(
    `${BASE}/sessions/${encodeURIComponent(id)}/history?${query}`, { signal, cache: "no-store" },
  );
}

export function getSessionHistoryPage(
  id: string,
  options: Partial<Record<"before" | "refresh" | "coverage" | "revision" | "target", string | null>>,
  signal?: AbortSignal,
) {
  const query = new URLSearchParams({ turns: "40" });
  for (const [name, value] of Object.entries(options)) if (value) query.set(name, value);
  return jsonStrict<HistoryResult & { page: HistoryPage }>(
    `${BASE}/sessions/${encodeURIComponent(id)}/history?${query}`,
    signal ? { signal } : undefined,
  );
}

export interface HistoryToolDetail {
  content: string;
  diff: import("@/components/chat/blocks/types").EditDiffPayload | null;
}

export function getHistoryTool(id: string, key: string) {
  return jsonStrict<HistoryToolDetail>(
    `${BASE}/sessions/${encodeURIComponent(id)}/history/tools/${encodeURIComponent(key)}`,
  );
}

// 停止一个会话（P2 共享契约 4）。POST /api/sessions/{id}/stop → 202 { stopped: true }。
// 语义由后端定：running turn 走协作式停止；waiting subagent 级联 stop 全部运行中
// 后代；idle 会话是 no-op，同样返回 202。侧栏子会话行不持有子会话的 socket
// （socket 归 ChatStream 且只给已打开的会话开），所以停止子任务只能走 HTTP；
// 成功后状态刷新依赖既有 subagent.status WS 事件，这里不做乐观改写。
// ⚠️ 202 的 stopped 恒为 true（idle 也受理），实际做了什么看 mode：running/parked/
// waiting = 已发出停止，idle = 无任务可停，stale = 执行器已失联、没有进程可停，
// 清掉失联标记（cleared = 已清理的会话 id；空 = 没清成）。调用方不得仅凭 stopped
// 显示成功。
export interface StopSessionResult {
  stopped: boolean;
  mode?: "running" | "parked" | "waiting" | "idle" | "stale";
  cleared?: string[];
}
export async function stopSession(id: string) {
  return json<StopSessionResult>(`${BASE}/sessions/${id}/stop`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({}),
  });
}

// Per-session cumulative model usage (TopBar counter). The live `usage` WS
// event only fires on turns; this fetch shows a session's accumulated stats
// right after switching to it. Backed by the persistent usage log, so totals
// survive runtime restarts (usage-stats-design.md §5).
export async function getSessionUsage(id: string) {
  return json<{ ok: boolean; usage: (SessionUsage & { cache_hit_ratio?: number }) | null }>(
    `${BASE}/sessions/${id}/usage`,
  );
}

// ---- linked sessions(topbar-unification.md §3) ----
// 会话关联管理使用 relations。旧的候选列表继续使用 members / incoming。
// members = 我订阅/派活的对象——rel 是关系来源(派活/订阅),subscriptions 是
// 回传方式(进度 digest / 结束时 terminal),二者独立;incoming = 谁在订阅我/派我。
// 面板打开 2s 轮询、徽标 5s 轮询;404 = 旧 sidecar 无此端点,前端整个 chip 隐藏。
export type SubscriptionWant = "digest" | "terminal";

export interface SessionSubscription {
  want: SubscriptionWant;
  since: number;
}

export interface LinkedMember {
  id: string;
  title: string;
  type: string;
  // spawned/delegated/mounted 只会出现在旧索引残留里,面板不再产生它们。
  rel: "assigned" | "watching" | "spawned" | "delegated" | "mounted";
  /** 本会话对该目标的订阅登记(可为空 = 只派活未订阅)。 */
  subscriptions: SessionSubscription[];
  // stale = 登记在跑但执行器已退出/重启后无法确认完成（registry.STALE），不是 missing。
  live_status: "working" | "waiting" | "idle" | "done" | "failed" | "stopped" | "stale" | "unknown" | "missing";
  updated: number | null;
  terminal: boolean;
}

export const relationDirections = ["watching", "watching_me", "assigned", "assigned_me"] as const;
export type RelationDirection = (typeof relationDirections)[number];
export type RelationAction = RelationDirection | "orphan";

export interface SessionRelation extends Omit<LinkedMember, "rel">, Record<RelationDirection, boolean> {
  incoming_subscriptions: SessionSubscription[];
  state: "available" | "unavailable" | "missing";
  stale_watch: boolean;
  readonly: boolean;
  actions: RelationAction[];
}

export async function unlinkSession(id: string, target: string, action: RelationAction, staleOnly = false) {
  const guard = staleOnly ? "?stale_only=true" : "";
  return json<{ ok: boolean; target: string; relation: RelationAction; removed: number; error?: string; detail?: { error?: string } }>(
    `${BASE}/sessions/${encodeURIComponent(id)}/relations/${encodeURIComponent(target)}/${action}${guard}`,
    { method: "DELETE" },
  );
}

export interface LinkedReport {
  relations?: SessionRelation[];
  ok: boolean;
  /** 行主的 subscriptions = 它订阅我的方式。 */
  incoming: Array<Omit<LinkedMember, "rel"> & { rel: LinkedMember["rel"] | "watching_me" | "assigned_me" }>;
  members: LinkedMember[];
  live: number;
  error?: string;
}

export async function getLinkedSessions(id: string) {
  return json<LinkedReport>(`${BASE}/sessions/${id}/linked`);
}

export interface SubscribeResult {
  detail?: { error?: string };
  ok: boolean;
  watched?: boolean;
  want?: SubscriptionWant;
  status?: string;
  /** 目标已终态且要终态回传:不登记,直接带回已有结果。 */
  already_settled?: boolean;
  result_summary?: string;
  error?: string;
}

/** 主动订阅(面板入口):want 缺省 digest(回传进度);main 会话没有终态,
 *  terminal 由服务端拒绝并提示改用 digest(非 2xx 的错误体同样带 ok:false)。 */
export async function subscribeSession(id: string, target: string, want: SubscriptionWant = "digest") {
  return json<SubscribeResult>(`${BASE}/sessions/${id}/subscriptions`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ target, want }),
  });
}

/** 取消本会话对 target 的订阅(digest 与 terminal 一并移除);只停回传,
 *  不动派活关系与对方会话。 */
export async function cancelSessionSubscription(id: string, target: string) {
  return json<{ ok: boolean; watched: boolean; error?: string }>(`${BASE}/sessions/${id}/subscriptions/${target}`, {
    method: "DELETE",
  });
}

// ---- session goal (goal-design.md §4.4) ----
export async function getSessionGoal(id: string) {
  return json<{ ok: boolean; goal: Goal | null; error?: string }>(`${BASE}/sessions/${id}/goal`);
}

export async function setSessionGoal(
  id: string,
  body: { objective?: string; status?: GoalStatus; confirm?: boolean; expected_goal_id?: string },
) {
  return json<{ ok: boolean; goal?: Goal; needs_confirm?: boolean; error?: string }>(
    `${BASE}/sessions/${id}/goal`,
    { method: "PUT", headers: H, body: JSON.stringify(body) },
  );
}

export async function clearSessionGoal(id: string) {
  return json<{ ok: boolean; cleared: boolean; error?: string }>(`${BASE}/sessions/${id}/goal`, {
    method: "DELETE",
  });
}

// ---- subagent 拆分方案（P2 共享契约 2）：WS 上行帧的发送辅助 --------------
// 帧在会话 socket 上发送（ChatStream 的 engine 持有 per-session 连接），这里
// 只负责帧形状——与 /subagent 拆分命令的下行 subagent.plan 事件配对。
export type SubagentPlanFrame =
  | { type: "subagent.plan.confirm"; plan_id: string; subtasks?: import("../types").SubagentPlanSubtask[] }
  | { type: "subagent.plan.cancel"; plan_id: string };

/** 确认拆分方案。`subtasks` 传用户在卡片里编辑过的版本（缺省 = 原样采纳）；
 *  runtime 逐个 spawn，走既有 spawn 流程与 subagent.spawned 事件。 */
export function subagentPlanConfirmFrame(
  plan_id: string,
  subtasks?: import("../types").SubagentPlanSubtask[],
): SubagentPlanFrame {
  return subtasks?.length
    ? { type: "subagent.plan.confirm", plan_id, subtasks }
    : { type: "subagent.plan.confirm", plan_id };
}

/** 丢弃拆分方案（卡片上的「取消」）。 */
export function subagentPlanCancelFrame(plan_id: string): SubagentPlanFrame {
  return { type: "subagent.plan.cancel", plan_id };
}
// ---- session files (Settings → 会话文件) ----
export async function listSessionFileDirs() {
  return json<{ ok: boolean; sessions: import("../types").SessionDirSummary[] }>(
    `${BASE}/session-files/dirs`,
  );
}
export async function listSessionDirFiles(
  project_slug: string,
  session_id: string,
  sub?: string,
) {
  const q = sub ? `&sub=${encodeURIComponent(sub)}` : "";
  return json<{ ok: boolean; path: string; entries: import("../types").SessionDirEntry[] }>(
    `${BASE}/session-files/list?project_slug=${project_slug}&session_id=${session_id}${q}`,
  );
}
export async function deleteSessionFile(project_slug: string, session_id: string, path: string) {
  return json<{ ok: boolean; error?: string; unregistered?: boolean }>(
    `${BASE}/session-files/file`,
    { method: "DELETE", headers: H, body: JSON.stringify({ project_slug, session_id, path }) },
  );
}
export async function deleteSessionDir(project_slug: string, session_id: string, path?: string) {
  return json<{ ok: boolean; error?: string; files_removed?: number }>(
    `${BASE}/session-files/dir`,
    { method: "DELETE", headers: H, body: JSON.stringify({ project_slug, session_id, path }) },
  );
}
export async function revealSessionFile(project_slug: string, session_id: string, path: string) {
  return json<{ ok: boolean; error?: string }>(`${BASE}/session-files/reveal`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ project_slug, session_id, path }),
  });
}
/** 一键清理:删除所有「会话已删但文件残留」的目录(活跃会话不受影响)。 */
export async function cleanupOrphanSessionDirs() {
  return json<{
    ok: boolean;
    removed: { project_slug: string; session_id: string; bytes: number }[];
    failed: { project_slug: string; session_id: string; error: string }[];
    freed_bytes: number;
  }>(`${BASE}/session-files/cleanup-orphans`, { method: "POST", headers: H });
}

// ---- 任务清单编排（subagent-plan-orchestration-design.md §2/P3）------------
// 读面 REST + 用户侧确认/取消（写面的其余入口是 agent 的 plan 工具）。
export async function listSessionPlans(sessionId: string) {
  return jsonStrict<import("../types").Plan[]>(
    `${BASE}/sessions/${sessionId}/plans`,
  );
}

export async function confirmSessionPlan(sessionId: string, planId: string) {
  return json<{ ok: boolean; error?: string; plan?: import("../types").Plan }>(
    `${BASE}/sessions/${sessionId}/plans/${planId}/confirm`,
    { method: "POST" },
  );
}

export async function cancelSessionPlan(sessionId: string, planId: string) {
  return json<{ ok?: boolean; plan?: import("../types").Plan }>(
    `${BASE}/sessions/${sessionId}/plans/${planId}/cancel`,
    { method: "POST" },
  );
}

// ---- AgentTeam (agent-team-design.md §5.1 / §6 P1) ----
// 状态一律由 runtime 的 teams.status 计算（§5.9 唯一权威来源），前端不自己判态。

export async function listTeams(project_slug?: string, client = "main") {
  const q = new URLSearchParams({ client });
  if (project_slug) q.set("project_slug", project_slug);
  return json<{ ok: boolean; teams: import("../types").Team[] }>(
    `${BASE}/teams?${q.toString()}`,
  );
}

export async function getTeam(teamId: string, client = "main") {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}?client=${encodeURIComponent(client)}`,
  );
}

/** 团队成本聚合（backlog P2-5）。独立端点、低频拉取——不塞进状态刷新热路径。 */
export async function getTeamUsage(teamId: string, days = 30) {
  return json<{
    ok: boolean;
    days?: number;
    members?: Array<{
      instance_id: string;
      display_name: string;
      agent_id: string;
      input_tokens: number;
      output_tokens: number;
      total_tokens: number;
      calls: number;
    }>;
    total?: {
      input_tokens: number;
      output_tokens: number;
      total_tokens: number;
      calls: number;
    };
    error?: string;
  }>(`${BASE}/teams/${encodeURIComponent(teamId)}/usage?days=${days}`);
}

export async function createTeam(req: {
  name: string;
  project_slug?: string;
  agent_id?: string;
  workspace?: string;
  context_folders?: string[];
  primary_folder?: string | null;
}) {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams`,
    { method: "POST", headers: H, body: JSON.stringify(req) },
  );
}

export async function patchTeam(teamId: string, patch: Record<string, unknown>) {
  return json<{ ok: boolean; team?: import("../types").Team; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function deleteTeam(teamId: string, force = false) {
  // 防呆：runtime 拒绝删除有活 turn 的团队（点名成员）；force 才放行。
  return json<{ ok: boolean; error?: string; live?: string[] }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}${force ? "?force=1" : ""}`,
    { method: "DELETE" },
  );
}

export async function addTeamMember(
  teamId: string,
  req: { agent_id: string; display_name?: string; role?: "leader" | "member" },
) {
  return json<{
    ok: boolean;
    member?: { instance_id: string; session_id: string };
    team?: import("../types").Team;
    error?: string;
  }>(`${BASE}/teams/${encodeURIComponent(teamId)}/members`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(req),
  });
}

export async function patchTeamMember(
  teamId: string,
  instanceId: string,
  patch: { display_name?: string; role?: "leader" | "member" },
) {
  return json<{ ok: boolean; member?: unknown; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function removeTeamMember(teamId: string, instanceId: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "DELETE" },
  );
}

/** 用户打开了成员工作台 → done 转 idle（§3.3 seen 语义，每客户端独立记）。 */
export async function markTeamMemberSeen(
  teamId: string,
  instanceId: string,
  client = "main",
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/seen?client=${encodeURIComponent(client)}`,
    { method: "POST" },
  );
}

/** @投递（§5.2）。返回三态回执；stalled 时不要自动重发（§5.3.3）。 */
export async function deliverToMember(
  teamId: string,
  req: {
    instance_id?: string; agent_id?: string; text: string; wait?: boolean;
    /** v1.3：话题（缺省 main）与幂等键（同键同载荷返回原回执）。 */
    topic_id?: string; action_key?: string;
  },
  client = "main",
) {
  return json<import("../types").DeliverReceipt>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/deliver?client=${encodeURIComponent(client)}`,
    { method: "POST", headers: H, body: JSON.stringify(req) },
  );
}

// ---- AgentTeam 团队空间 v1.3（P08–P09：话题 / 模式 / 停止 / 回执台账）----

export async function patchTeamMemberLimits(
  teamId: string, instanceId: string,
  patch: { duty?: string; restrict_tools?: string[]; deny_tools?: string[] },
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function listTeamTopics(teamId: string) {
  return json<{ ok: boolean; topics?: import("../types").TeamTopic[]; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics`,
  );
}

export async function createTeamTopic(teamId: string, title: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; code?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics`,
    { method: "POST", headers: H, body: JSON.stringify({ title }) },
  );
}

/** PATCH 话题：改标题 / 全量替换挂载（``mounts``，每条必须明确写给本团队在编实例）。 */
export async function patchTeamTopic(
  teamId: string,
  topicId: string,
  patch: { title?: string; mounts?: Array<{ folder: string; instance_ids: string[] }> },
) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}`,
    { method: "PATCH", headers: H, body: JSON.stringify(patch) },
  );
}

export async function deleteTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; code?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}`,
    { method: "DELETE" },
  );
}

/** 停止讨论：待派发撤销、在途请求取消、迟到结果只落记录。幂等。 */
export async function stopTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/stop`,
    { method: "POST" },
  );
}

/** 续开：新一代 + 重置预算；不重放旧动作。 */
export async function resumeTeamTopic(teamId: string, topicId: string) {
  return json<{ ok: boolean; topic?: import("../types").TeamTopic; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/resume`,
    { method: "POST" },
  );
}

/** 用户显式重试一条 failed 投递：新动作键 + retry_of 关联旧记录；非 failed 拒绝。 */
export async function retryTeamDelivery(teamId: string, deliveryId: string, requestId: string) {
  return json<{
    ok: boolean; receipt?: string; reason?: string; replay?: boolean;
    delivery_id?: string; retry_of?: string; error?: string;
  }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/deliveries/${encodeURIComponent(deliveryId)}/retry`,
    { method: "POST", headers: H, body: JSON.stringify({ request_id: requestId }) },
  );
}

export async function fetchTopicDeliveries(teamId: string, topicId: string) {
  return json<{ ok: boolean; deliveries?: import("../types").TopicDelivery[]; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/topics/${encodeURIComponent(topicId)}/deliveries`,
  );
}

// ---- AgentTeam 记忆分层（agent-team-design §5.4）----

/** 团队共享记忆 TEAM.md（注入团队全部成员 + 主会话的 turn）。 */
export async function getTeamMd(teamId: string) {
  return json<{ ok: boolean; text?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/team-md`,
  );
}

export async function putTeamMd(teamId: string, text: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/team-md`,
    { method: "PUT", headers: H, body: JSON.stringify({ text }) },
  );
}

/** 实例记忆 notes.md（仅注入该成员实例的 turn）。 */
export async function getMemberNotes(teamId: string, instanceId: string) {
  return json<{ ok: boolean; text?: string; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/notes`,
  );
}

export async function putMemberNotes(teamId: string, instanceId: string, text: string) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/notes`,
    { method: "PUT", headers: H, body: JSON.stringify({ text }) },
  );
}

// ---- AgentTeam P2（2026-10-13 产品重构）：成员多会话 ----
/** 给成员开新会话（新上下文），建完即设为活跃。 */
export async function addTeamMemberSession(teamId: string, instanceId: string) {
  return json<{ ok: boolean; error?: string; session_id?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/sessions`,
    { method: "POST" },
  );
}

/** 删成员的一条会话；最后一条被删时成员一并移除（runtime 语义）。 */
export async function deleteTeamMemberSession(
  teamId: string,
  instanceId: string,
  sessionId: string,
) {
  return json<{ ok: boolean; error?: string }>(
    `${BASE}/teams/${encodeURIComponent(teamId)}/members/${encodeURIComponent(instanceId)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "DELETE" },
  );
}

// ---- running work (running-indicator-design §1) ----

/** `/api/running` 响应：运行中 turn 的会话 + 非 detached 后台命令。侧栏
 *  会话活动提示读取 sessions、waiting、compacting 和 blocked_goals。 */
export interface RunningWork {
  ok: boolean;
  sessions: Array<{ id: string; title: string }>;
  tasks: Array<{ id: string; title: string; command: string }>;
  count: number;
  /** 停在 interrupt 等用户应答的会话（ask_user/权限卡）。 */
  waiting?: Array<{ id: string; kind: string }>;
  /** 正在摘要或写回上下文的会话 ID。 */
  compacting?: string[];
  /** 目标受阻的会话 ID。 */
  blocked_goals?: string[];
}

export async function listRunning(): Promise<RunningWork> {
  return json<RunningWork>(`${BASE}/running`);
}

// ---- lastwords 恢复确认（docs/lastwords-design.md；2026-11-16 产品化）----
// 同一个端点两种语义：默认 = 确认续跑；dismiss:true = 用户放弃。
// 不存在单独的 dismiss 端点——别另找。

/** 确认续跑挂起的遗言条目。`ok:false + error:"no_pending"` = 条目已过期/
 *  已处置（TTL 或已被别处确认/忽略），调用方应提示而非重试。 */
/** 待确认续跑列表（2026-11-16）：WS 连上后主动拉，重建决策卡。
 *
 *  为什么不能只靠 WS 广播：后端 `_push_global_event` 只发**当前活着的
 *  socket**、无缓冲无重放，而遗言恢复在 sidecar 启动 +2s 就广播，前端
 *  重连间隔 3s → **真实帧经常先于 socket 就绪发出而静默丢失**（这是
 *  「遗言好像没触发过」的最后一环）。本拉取是那条链路的可靠兜底，
 *  也修「收件箱条目跨应用重启只剩跳会话、决策按钮丢失」——回调不可
 *  序列化，重启后必须靠列表重建。范式对齐 resyncDevSwapRun。 */
export async function listLastwordsPending() {
  return json<{ ok: boolean; pending?: LastwordsPending[]; recent?: LastwordsReceipt[] }>(
    `${BASE}/lastwords/pending`,
  );
}

export interface LastwordsPending {
  session_id: string;
  recovery_id?: string;
  uncertain?: boolean;
  updated_at?: number;
  head?: string;
  user_request_head?: string;
  reason?: string;
  bg_running?: number;
  bg_interrupted?: number;
  bg_interrupted_ids?: string[];
  tool_calls?: number;
  elapsed_s?: number;
  pending_at?: number;
}

export interface LastwordsReceipt {
  session_id: string;
  recovery_id: string;
  status: string;
  updated_at: number;
}

export async function resumeLastwords(sessionId: string, recoveryId?: string) {
  return json<{ ok: boolean; error?: string; status?: string; updated_at?: number }>(`${BASE}/lastwords/resume`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ session_id: sessionId, recovery_id: recoveryId }),
  });
}

/** 放弃恢复：清 pending + 删遗言文件。`had` = 是否真有条目被清
 *  （false = 本来就没有，幂等无害）。 */
export async function dismissLastwords(sessionId: string, recoveryId?: string) {
  return json<{ ok: boolean; had?: boolean; error?: string; status?: string; updated_at?: number }>(`${BASE}/lastwords/resume`, {
    method: "POST",
    headers: H,
    body: JSON.stringify({ session_id: sessionId, recovery_id: recoveryId, dismiss: true }),
  });
}

export type CodeModeRunDetail = import("@/components/chat/blocks/types").CodeModeHeader & {
  parentToolCallId: string;
  code: string;
  effectiveCode?: string;
  innerCalls: import("@/components/chat/blocks/types").CodeModeStep[];
  result?: string;
  error?: string;
};

const codeModeReads = new Map<string, Promise<CodeModeRunDetail>>();

export function getCodeModeRun(sessionId: string, runId: string) {
  const url = `${BASE}/sessions/${encodeURIComponent(sessionId)}/code-mode/runs/${encodeURIComponent(runId)}`;
  const inFlight = codeModeReads.get(url);
  if (inFlight) return inFlight;
  const request = jsonStrict<CodeModeRunDetail>(url, { cache: "no-store" }).finally(() => codeModeReads.delete(url));
  codeModeReads.set(url, request);
  return request;
}
