/**
 * 运行中任务统一面板（tasks-overview 方案 §2.1）的 API 客户端。
 *
 * it_1（后端聚合端点）未合入期间，`getTasksOverview` 遇 404/旧 sidecar 抛错，
 * 由 lib/tasksOverview 的 hub 兜底为空态——前端先落地不阻塞联调。
 */

import { BASE, H } from "./core";

/** 六类句柄的 kind（与后端聚合 API 的分组一一对应）。 */
export type TaskHandleKind = "turn" | "schedule" | "plan" | "run" | "goal" | "delegation";

/**
 * 句柄三态（2026-11-21 分类修订）：总览视图按「执行中 / 等你处理 / 已排期」
 * 三档分组。phase 由服务端按真源判定（parked turn → waiting、schedule →
 * scheduled、其余 → running），旧 sidecar 无此字段时前端按 kind/stoppable
 * 兜底派生（见 normalizeTasksOverview）。
 */
export type TaskPhase = "running" | "waiting" | "scheduled";

export const TASK_PHASES: readonly TaskPhase[] = ["running", "waiting", "scheduled"];

/** 统一句柄形状（方案 §2.1）：跨六类可共用的渲染/停止字段。 */
export interface TaskHandle {
  kind: TaskHandleKind;
  /** 三态分类（服务端真源判定；normalizeTasksOverview 恒赋值；手写句柄
   * 字面量可省略——读取走 phaseOf()，缺省按 running 处理）。 */
  phase?: TaskPhase;
  /** Supplied for parked turns only. Older runtimes only provide phase. */
  waiting_kind?: "user_question" | "permission_request" | "version_propose" | "unknown";
  /** turn/goal = session id；schedule/plan/run/delegation = 各域自己的 id。 */
  id: string;
  title: string;
  /** 行内副文案（turn 的「第 3 轮 · 已 12 分钟」、plan 的 items 等）。 */
  detail?: string;
  /** 可跳转会话的句柄带 sid；delegation 无（外部会话）。 */
  session_id?: string;
  /** epoch 秒（turn/plan/run/goal/delegation）。 */
  started_at?: number;
  /** schedule 专用：下次触发的 epoch 秒（2026-11-21 契约修订：后端
   * next_run_at 本就是数字，前端格式化为本地语言/时区展示，不再收字符串）。 */
  next_fire_at?: number;
  /** 不可停止的待处理会话只提供跳转操作。 */
  stoppable?: boolean;
  /** stoppable=false 时的原因说明。 */
  stop_hint?: string;
}

/** GET /api/tasks/overview 的载荷（六组全量）。 */
export interface TasksOverview {
  turns: TaskHandle[];
  scheduled: TaskHandle[];
  subagents: TaskHandle[];
  runs: TaskHandle[];
  goals: TaskHandle[];
  delegations: TaskHandle[];
}

export function emptyTasksOverview(): TasksOverview {
  return {
    turns: [],
    scheduled: [],
    subagents: [],
    runs: [],
    goals: [],
    delegations: [],
  };
}

/** 拉一次总览。非 2xx（旧 sidecar 404 / sidecar 未起）抛错，调用方兜底。 */
export async function getTasksOverview(): Promise<TasksOverview> {
  const res = await fetch(`${BASE}/tasks/overview`, { headers: H });
  if (!res.ok) throw new Error(`tasks/overview ${res.status}`);
  return (await res.json()) as TasksOverview;
}

/**
 * 停止请求的强类型载荷：plan 的 cancel 是 per-session 路由（plan_id 全局
 * 不唯一），后端对缺 session_id 的 plan 停止回 400（tasks_overview.py
 * StopRequest 契约）——类型层面就强制带上，编译期拦住漏参调用。
 */
export type StopOverviewItemRequest =
  | { kind: Extract<TaskHandleKind, "plan">; id: string; session_id: string }
  | { kind: Exclude<TaskHandleKind, "plan">; id: string; session_id?: string };

/** 统一停止门面：POST /api/tasks/overview/stop。plan 必带 session_id，
 * 其余五类 session_id 可选透传（有则一并送，服务端不依赖）。 */
export async function stopTasksOverviewItem(req: StopOverviewItemRequest): Promise<void> {
  const body: Record<string, unknown> = { kind: req.kind, id: req.id };
  if (req.session_id) body.session_id = req.session_id;
  const res = await fetch(`${BASE}/tasks/overview/stop`, {
    method: "POST",
    headers: H,
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`tasks/overview/stop ${res.status}`);
}

// ---- 已完成子代理历史（P2 任务中心）------------------------------------------------
//
// 契约 = 后端 tasks_overview.py（feat/p2-tasks-api）：
//   GET  /api/tasks/subagents?status&agent_id&team_id&origin_kind&completed_from&completed_to&include_archived&limit&offset
//        → { ok, subagents[], total, offset, limit, status_counts{success,failed,stopped} }
//   POST /api/tasks/subagents/archive        { session_ids[1..200], request_id? }
//        → { archived[{session_id,archived_at}], already_archived[], skipped[{session_id,reason}], undo_token, undo_expires_at }
//   POST /api/tasks/subagents/archive/undo   { undo_token } → { unarchived[], skipped[] }
//   GET  /api/tasks/subagents/archive/status → { policy{auto_archive_enabled,auto_archive_after_days,retention_days}, stats, undo_ttl_s }
// 词汇：持久化 stopped 在前端显示为 cancelled；归档只改会话索引元数据（结果/产物不动）。

/** 前端三格终态。服务端 stopped 归入 cancelled。 */
export type SubagentOutcome = "success" | "failed" | "cancelled";

export type SubagentStatusFilter = SubagentOutcome | null;

export interface SubagentHistoryItem {
  /** 子代理会话 id（= 归档/撤销用的 session_id）。 */
  id: string;
  session_id: string;
  /** 发起它的父会话（「打开所属会话」的落点）；可缺。 */
  parent_session_id?: string;
  project_slug?: string;
  title: string;
  /** 历史只收终态；running/waiting/queued/unknown 仅作客户端兜底（绝不可清理）。 */
  status: SubagentOutcome | "running" | "waiting" | "queued" | "unknown";
  agent_id: string | null;
  team_id: string | null;
  /** epoch 秒。 */
  started_at?: number;
  ended_at?: number;
  duration_s?: number;
  /** 服务端 result_summary 或 goal。 */
  detail?: string;
  archived: boolean;
}

export type HistoryRange = "all" | "24h" | "7d" | "30d";
export const HISTORY_RANGES: readonly HistoryRange[] = ["all", "24h", "7d", "30d"];

export interface HistoryFilters {
  status: SubagentStatusFilter;
  agentId: string | null;
  teamId: string | null;
  range: HistoryRange;
}

export const DEFAULT_HISTORY_FILTERS: HistoryFilters = {
  status: null,
  agentId: null,
  teamId: null,
  range: "all",
};

export const HISTORY_PAGE_SIZE = 20;
/** 后端单批上限（ARCHIVE_BATCH_MAX）；前端每页 20，正常不会触及。 */
export const HISTORY_BATCH_MAX = 200;

/** 撤销窗口上限（秒）：与服务端 ARCHIVE_UNDO_TTL_S 取最小值。 */
export const HISTORY_UNDO_TTL_S = 8;

export interface SubagentHistoryPage {
  items: SubagentHistoryItem[];
  /** 当前筛选下的总数（分页前）。 */
  total: number;
  offset: number;
  limit: number;
  /** 当前筛选下的成功/失败/取消计数（分页前，不受勾选影响）。 */
  counts: Record<SubagentOutcome, number>;
}

export interface HistorySkip {
  id: string;
  /** 稳定原因码：running（进行中/等待/有存活后代）、archived（已归档）、missing（不存在/写失败）。 */
  reason: "running" | "archived" | "missing";
}

/** 历史区错误码（i18n key = right.tasksOverview.history.errors.<code>）。 */
export type HistoryError =
  | "loadFailed"
  | "cleanupFailed"
  | "undoFailed"
  | "archiveFailed"
  | "settingsFailed";

export interface HistoryCleanupResult {
  /** 本次真正归档的条数。 */
  archived: number;
  /** 本次归档的 id（乐观移除用；服务端真值随后回拉覆盖）。 */
  archived_ids: string[];
  skipped: HistorySkip[];
  /** 为空 = 没有可撤销的归档，前端不显示撤销条。 */
  undo_token: string | null;
  undo_ttl_s: number | null;
}

/** 自动归档策略（服务端只读：settings.subagent.auto_archive，本版本无写端点）。 */
export interface HistorySettings {
  auto_archive: boolean;
  archive_after_days: number;
  retain_days: number;
  source: "settings" | "default";
}

export const DEFAULT_HISTORY_SETTINGS: HistorySettings = {
  auto_archive: false,
  archive_after_days: 7,
  retain_days: 30,
  source: "default",
};

function str(v: unknown): string | undefined {
  return typeof v === "string" && v ? v : undefined;
}
function num(v: unknown): number | undefined {
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}

const OUTCOME_OF: Record<string, SubagentOutcome> = {
  success: "success", done: "success", failed: "failed", stopped: "cancelled", cancelled: "cancelled",
};
const NON_TERMINAL = new Set(["running", "waiting", "queued"]);

/** 任意未知载荷 → 合法 SubagentHistoryItem[]（缺 id 丢弃；未知 status 收敛为 unknown）。 */
export function normalizeSubagentHistory(raw: unknown): SubagentHistoryItem[] {
  if (!Array.isArray(raw)) return [];
  const out: SubagentHistoryItem[] = [];
  for (const r of raw) {
    if (!r || typeof r !== "object") continue;
    const h = r as Record<string, unknown>;
    const id = str(h.session_id) ?? str(h.id);
    if (!id) continue;
    const rawStatus = typeof h.status === "string" ? h.status : "";
    const status: SubagentHistoryItem["status"] = OUTCOME_OF[rawStatus] ?? (NON_TERMINAL.has(rawStatus) ? (rawStatus as SubagentHistoryItem["status"]) : "unknown");
    const started = num(h.started_at) ?? num(h.created);
    const ended = num(h.ended_at) ?? num(h.completed_at);
    out.push({
      id,
      session_id: str(h.session_id) ?? id,
      parent_session_id: str(h.parent_session_id),
      project_slug: str(h.project_slug),
      title: str(h.title) ?? id,
      status,
      agent_id: str(h.agent_id) ?? null,
      team_id: str(h.team_id) ?? null,
      started_at: started,
      ended_at: ended,
      duration_s: started !== undefined && ended !== undefined ? Math.max(0, ended - started) : num(h.duration_s),
      detail: str(h.detail) ?? str(h.result_summary) ?? str(h.goal),
      archived: h.archived === true || num(h.archived_at) !== undefined,
    });
  }
  return out;
}

export function emptyHistoryPage(): SubagentHistoryPage {
  return { items: [], total: 0, offset: 0, limit: HISTORY_PAGE_SIZE, counts: { success: 0, failed: 0, cancelled: 0 } };
}

export function normalizeHistoryPage(raw: unknown): SubagentHistoryPage {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const items = normalizeSubagentHistory(p.subagents ?? p.items);
  const c = (p.status_counts ?? p.counts ?? {}) as Record<string, unknown>;
  return {
    items,
    total: num(p.total) ?? items.length,
    offset: num(p.offset) ?? 0,
    limit: num(p.limit) ?? HISTORY_PAGE_SIZE,
    counts: {
      success: num(c.success) ?? 0,
      failed: num(c.failed) ?? 0,
      cancelled: num(c.cancelled) ?? num(c.stopped) ?? 0,
    },
  };
}

export function normalizeHistorySettings(raw: unknown): HistorySettings {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const policy = (p.policy ?? p) as Record<string, unknown>;
  return {
    auto_archive: policy.auto_archive_enabled === true || policy.auto_archive === true,
    archive_after_days: num(policy.auto_archive_after_days) ?? num(policy.archive_after_days) ?? DEFAULT_HISTORY_SETTINGS.archive_after_days,
    retain_days: num(policy.retention_days) ?? num(policy.retain_days) ?? DEFAULT_HISTORY_SETTINGS.retain_days,
    source: policy.source === "settings" ? "settings" : "default",
  };
}

/** 服务端跳过原因 → 前端三类；already_archived 条目并入 archived。 */
function toSkip(o: unknown): HistorySkip | null {
  if (!o || typeof o !== "object") return null;
  const s = o as Record<string, unknown>;
  const id = str(s.session_id) ?? str(s.id);
  if (!id) return null;
  const reason = str(s.reason);
  if (reason === "not_terminal" || reason === "has_live_children" || reason === "running") return { id, reason: "running" };
  if (reason === "already_archived" || reason === "archived") return { id, reason: "archived" };
  return { id, reason: "missing" };
}

export function normalizeHistoryCleanup(raw: unknown): HistoryCleanupResult {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const skipped: HistorySkip[] = [];
  for (const s of Array.isArray(p.skipped) ? p.skipped : []) {
    const x = toSkip(s);
    if (x) skipped.push(x);
  }
  for (const s of Array.isArray(p.already_archived) ? p.already_archived : []) {
    const x = toSkip({ ...((s as Record<string, unknown>) ?? {}), reason: "already_archived" });
    if (x) skipped.push(x);
  }
  const archivedIds = (Array.isArray(p.archived) ? p.archived : []).flatMap((a) => {
    const id = str((a as Record<string, unknown> | null)?.session_id);
    return id ? [id] : [];
  });
  const expires = num(p.undo_expires_at);
  return {
    archived: num(p.archived_count) ?? archivedIds.length,
    archived_ids: archivedIds,
    skipped,
    undo_token: str(p.undo_token) ?? null,
    // 服务端给的是绝对到期时刻；客户端时钟可能偏差，只在 1..上限内取值
    undo_ttl_s: expires === undefined ? null : Math.min(HISTORY_UNDO_TTL_S, Math.max(1, Math.round(expires - Date.now() / 1000))),
  };
}

const RANGE_SECONDS: Record<Exclude<HistoryRange, "all">, number> = { "24h": 86_400, "7d": 7 * 86_400, "30d": 30 * 86_400 };

/** 时间范围 → completed_from（epoch 秒）；all 返回 null（不下发）。 */
export function historySince(range: HistoryRange, nowSec: number): number | null {
  if (range === "all") return null;
  return nowSec - RANGE_SECONDS[range];
}

/** 筛选 → 查询参数（空值不下发；range 换算成 completed_from）。 */
export function buildHistoryQuery(f: HistoryFilters, offset = 0, nowSec = Math.floor(Date.now() / 1000)): string {
  const q = new URLSearchParams();
  if (f.status) q.set("status", f.status);
  if (f.agentId) q.set("agent_id", f.agentId);
  if (f.teamId) q.set("team_id", f.teamId);
  const since = historySince(f.range, nowSec);
  if (since !== null) q.set("completed_from", String(since));
  q.set("offset", String(Math.max(0, Math.floor(offset))));
  q.set("limit", String(HISTORY_PAGE_SIZE));
  return q.toString();
}

/** 客户端兜底过滤（服务端已筛时是恒等；mock/旧后端未筛时保证视图正确）。 */
export function filterHistory(items: SubagentHistoryItem[], f: HistoryFilters, nowSec = Math.floor(Date.now() / 1000)): SubagentHistoryItem[] {
  const since = historySince(f.range, nowSec);
  return items.filter((it) => {
    if (f.status && it.status !== f.status) return false;
    if (f.agentId && it.agent_id !== f.agentId) return false;
    if (f.teamId && it.team_id !== f.teamId) return false;
    if (since !== null && !(it.ended_at !== undefined && it.ended_at >= since)) return false;
    return true;
  });
}

/** 成功/失败/取消计数（非终态不计入任何一格）。 */
export function historyCounts(items: SubagentHistoryItem[]): Record<SubagentOutcome, number> {
  const c: Record<SubagentOutcome, number> = { success: 0, failed: 0, cancelled: 0 };
  for (const it of items) if (it.status === "success" || it.status === "failed" || it.status === "cancelled") c[it.status] += 1;
  return c;
}

/** 可清理判定：只有终态且未归档可清理；其余按原因跳过（进行中/等待中/排队中绝不可清理）。 */
export function partitionCleanable(items: SubagentHistoryItem[]): { cleanable: SubagentHistoryItem[]; skipped: HistorySkip[] } {
  const cleanable: SubagentHistoryItem[] = [];
  const skipped: HistorySkip[] = [];
  for (const it of items) {
    if (it.status === "success" || it.status === "failed" || it.status === "cancelled") {
      if (it.archived) skipped.push({ id: it.id, reason: "archived" });
      else cleanable.push(it);
    } else {
      skipped.push({ id: it.id, reason: "running" });
    }
  }
  return { cleanable, skipped };
}

/** 是否有任一筛选生效（「清理已完成」的语义 = 清理当前筛选结果）。 */
export function hasHistoryFilter(f: HistoryFilters): boolean {
  return Boolean(f.status || f.agentId || f.teamId || f.range !== "all");
}

/** 撤销剩余秒数（向上取整，1..ttl；到期返回 0）。 */
export function undoRemainingSeconds(deadlineMs: number, nowMs: number): number {
  return Math.max(0, Math.ceil((deadlineMs - nowMs) / 1000));
}

/** 清理反馈（幂等）：同一操作重复提交时 archived=0 不报错，按「已无可清理项」反馈。 */
export function cleanupFeedback(res: HistoryCleanupResult): "done" | "nothing" | "partial" {
  const partial = res.skipped.length > 0;
  if (res.archived === 0) return partial ? "partial" : "nothing";
  return partial ? "partial" : "done";
}

export function mergeSkipped(prev: HistorySkip[], next: HistorySkip[]): HistorySkip[] {
  const seen = new Set(prev.map((s) => s.id));
  return [...prev, ...next.filter((s) => !seen.has(s.id))];
}

/** 幂等键：同一次点击意图内复用（重试/并发点击不会二次归档）。 */
function newRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`;
}

async function getJson<T>(url: string, norm: (raw: unknown) => T): Promise<T> {
  const res = await fetch(url, { headers: H });
  if (!res.ok) throw new Error(`${url} ${res.status}`);
  return norm(await res.json());
}

async function postJson<T>(url: string, body: unknown, norm: (raw: unknown) => T): Promise<T> {
  const res = await fetch(url, { method: "POST", headers: H, body: JSON.stringify(body) });
  if (!res.ok) throw new Error(`${url} ${res.status}`);
  return norm(await res.json());
}

/** GET /api/tasks/subagents：筛选 + 分页 + 计数（只含终态，默认不含已归档）。 */
export async function getSubagentHistory(f: HistoryFilters, offset = 0): Promise<SubagentHistoryPage> {
  return getJson(`${BASE}/tasks/subagents?${buildHistoryQuery(f, offset)}`, normalizeHistoryPage);
}

/** POST /api/tasks/subagents/archive：必须显式给 ids（服务端 extra=forbid，
 *  没有按筛选批量归档的形态）。ids 为空直接拒绝——不发空批。 */
export async function cleanupSubagentHistory(_f: HistoryFilters, ids: string[]): Promise<HistoryCleanupResult> {
  const batch = [...new Set(ids)].slice(0, HISTORY_BATCH_MAX);
  if (batch.length === 0) return { archived: 0, archived_ids: [], skipped: [], undo_token: null, undo_ttl_s: null };
  return postJson(`${BASE}/tasks/subagents/archive`, { session_ids: batch, request_id: newRequestId() }, normalizeHistoryCleanup);
}

export async function undoCleanupSubagentHistory(undoToken: string): Promise<{ restored: number }> {
  return postJson(`${BASE}/tasks/subagents/archive/undo`, { undo_token: undoToken }, (r) => {
    const p = (r ?? {}) as Record<string, unknown>;
    return { restored: Array.isArray(p.unarchived) ? p.unarchived.length : 0 };
  });
}

export async function archiveSubagentHistory(id: string): Promise<HistoryCleanupResult> {
  return postJson(`${BASE}/tasks/subagents/archive`, { session_ids: [id] }, normalizeHistoryCleanup);
}

/** GET /api/tasks/subagents/archive/status：策略只读 + 统计。 */
export async function getHistorySettings(): Promise<HistorySettings> {
  return getJson(`${BASE}/tasks/subagents/archive/status`, normalizeHistorySettings);
}

/** 状态筛选项（与 counts 三格一致；null = 全部）。 */
export const HISTORY_STATUSES: readonly SubagentOutcome[] = ["success", "failed", "cancelled"];
