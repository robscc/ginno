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
  /** false = 按钮置灰 + tooltip 显示 stop_hint（如 parked ask_user 拒停）。 */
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
// ⚠️ 契约说明：以下端点在 e0c9858b 的后端尚未落地（tasks_overview.py 只有
// /overview 与 /overview/stop）。前端先行定义契约并用 mock 测试钉住；后端
// 合入前所有调用会被 404 兜底为「历史加载失败」而非白屏。字段归一化走
// normalizeSubagentHistory，服务端多给/少给字段都不炸组件。

/** 已完成子代理的终态。非终态（running/waiting/queued）不属于历史，不可清理。 */
export type SubagentOutcome = "success" | "failed" | "cancelled";

export interface SubagentHistoryItem {
  id: string;
  /** 所属会话（打开会话/日志入口的落点）；外部来源可缺。 */
  session_id?: string;
  title: string;
  status: SubagentOutcome | "running" | "waiting" | "queued" | "unknown";
  agent_id?: string | null;
  agent_name?: string | null;
  team_id?: string | null;
  team_name?: string | null;
  /** 来源：编排计划 / 调度 / workflow / 手动 / 其他。 */
  source: SubagentSource | "other";
  /** epoch 秒。 */
  started_at?: number;
  ended_at?: number;
  duration_s?: number;
  detail?: string;
  /** 日志/产物入口：true 才渲染对应按钮（失败项至少保留入口）。 */
  has_log?: boolean;
  has_artifacts?: boolean;
  archived?: boolean;
}

export type SubagentSource = "plan" | "schedule" | "workflow" | "manual";
export const SUBAGENT_SOURCES: readonly SubagentSource[] = ["plan", "schedule", "workflow", "manual"];

/** 时间范围筛选：全部 / 24 小时 / 7 天 / 30 天（按 ended_at 判定）。 */
export type HistoryRange = "all" | "24h" | "7d" | "30d";
export const HISTORY_RANGES: readonly HistoryRange[] = ["all", "24h", "7d", "30d"];

export interface HistoryFilters {
  agentId: string | null;
  teamId: string | null;
  source: SubagentSource | null;
  range: HistoryRange;
}

export const DEFAULT_HISTORY_FILTERS: HistoryFilters = {
  agentId: null,
  teamId: null,
  source: null,
  range: "all",
};

export const HISTORY_PAGE_SIZE = 20;

/** 撤销窗口（秒）：清理后 8 秒内可撤销，与后端 undo_ttl_s 取最小值。 */
export const HISTORY_UNDO_TTL_S = 8;

export interface SubagentHistoryPage {
  items: SubagentHistoryItem[];
  /** 当前筛选下的总数（分页前）。 */
  total: number;
  offset: number;
  limit: number;
  /** 当前筛选下的成功/失败/取消计数（分页前，不受勾选影响）。 */
  counts: Record<SubagentOutcome, number>;
  /** 筛选下拉选项（全局口径，不受筛选影响）。 */
  agents: Array<{ id: string; name: string }>;
  teams: Array<{ id: string; name: string }>;
}

export interface HistorySkip {
  id: string;
  /** 稳定原因码：running（进行中/等待/排队）、archived（已归档）、missing（已不存在）。 */
  reason: "running" | "archived" | "missing";
}

/** 历史区错误码（i18n key = right.tasksOverview.history.errors.<code>）。 */
export type HistoryError =
  | "loadFailed"
  | "cleanupFailed"
  | "undoFailed"
  | "archiveFailed"
  | "rerunFailed"
  | "settingsFailed";

export interface HistoryCleanupResult {
  deleted: number;
  skipped: HistorySkip[];
  /** 为空 = 后端不支持撤销，前端不显示撤销条。 */
  undo_token?: string | null;
  undo_ttl_s?: number;
}

export interface HistorySettings {
  auto_archive: boolean;
  archive_after_days: number;
  retain_days: number;
}

export const DEFAULT_HISTORY_SETTINGS: HistorySettings = {
  auto_archive: false,
  archive_after_days: 7,
  retain_days: 30,
};

function str(v: unknown): string | undefined {
  return typeof v === "string" && v ? v : undefined;
}
function num(v: unknown): number | undefined {
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}

/** 任意未知载荷 → 合法 SubagentHistoryItem[]（缺 id 丢弃；未知 status 收敛为 unknown）。 */
export function normalizeSubagentHistory(raw: unknown): SubagentHistoryItem[] {
  if (!Array.isArray(raw)) return [];
  const out: SubagentHistoryItem[] = [];
  const statuses = new Set(["success", "failed", "cancelled", "running", "waiting", "queued"]);
  const sources = new Set<string>(SUBAGENT_SOURCES);
  for (const r of raw) {
    if (!r || typeof r !== "object") continue;
    const h = r as Record<string, unknown>;
    const id = str(h.id) ?? str(h.plan_id) ?? str(h.task_id);
    if (!id) continue;
    const sid = str(h.session_id);
    out.push({
      id,
      session_id: sid,
      title: str(h.title) ?? str(h.session_title) ?? id,
      status: typeof h.status === "string" && statuses.has(h.status) ? (h.status as SubagentHistoryItem["status"]) : "unknown",
      agent_id: str(h.agent_id) ?? null,
      agent_name: str(h.agent_name) ?? str(h.origin_agent_name_snapshot) ?? null,
      team_id: str(h.team_id) ?? null,
      team_name: str(h.team_name) ?? str(h.origin_team_name_snapshot) ?? null,
      source: typeof h.source === "string" && sources.has(h.source) ? (h.source as SubagentSource) : "other",
      started_at: num(h.started_at),
      ended_at: num(h.ended_at),
      duration_s: num(h.duration_s),
      detail: str(h.detail),
      has_log: h.has_log === true,
      has_artifacts: h.has_artifacts === true,
      archived: h.archived === true,
    });
  }
  return out;
}

export function emptyHistoryPage(): SubagentHistoryPage {
  return { items: [], total: 0, offset: 0, limit: HISTORY_PAGE_SIZE, counts: { success: 0, failed: 0, cancelled: 0 }, agents: [], teams: [] };
}

function opts(v: unknown): Array<{ id: string; name: string }> {
  if (!Array.isArray(v)) return [];
  return v.flatMap((x) => {
    if (!x || typeof x !== "object") return [];
    const o = x as Record<string, unknown>;
    const id = str(o.id);
    return id ? [{ id, name: str(o.name) ?? id }] : [];
  });
}

export function normalizeHistoryPage(raw: unknown): SubagentHistoryPage {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const items = normalizeSubagentHistory(p.items ?? p.tasks);
  const c = (p.counts ?? {}) as Record<string, unknown>;
  return {
    items,
    total: num(p.total) ?? items.length,
    offset: num(p.offset) ?? 0,
    limit: num(p.limit) ?? HISTORY_PAGE_SIZE,
    counts: {
      success: num(c.success) ?? 0,
      failed: num(c.failed) ?? 0,
      cancelled: num(c.cancelled) ?? 0,
    },
    agents: opts(p.agents),
    teams: opts(p.teams),
  };
}

export function normalizeHistorySettings(raw: unknown): HistorySettings {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  return {
    auto_archive: p.auto_archive === true,
    archive_after_days: num(p.archive_after_days) ?? DEFAULT_HISTORY_SETTINGS.archive_after_days,
    retain_days: num(p.retain_days) ?? DEFAULT_HISTORY_SETTINGS.retain_days,
  };
}

export function normalizeHistoryCleanup(raw: unknown): HistoryCleanupResult {
  const p = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const reasons = new Set(["running", "archived", "missing"]);
  const skipped: HistorySkip[] = Array.isArray(p.skipped)
    ? p.skipped.flatMap((s) => {
        if (!s || typeof s !== "object") return [];
        const o = s as Record<string, unknown>;
        const id = str(o.id);
        if (!id) return [];
        const reason = typeof o.reason === "string" && reasons.has(o.reason) ? (o.reason as HistorySkip["reason"]) : "missing";
        return [{ id, reason }];
      })
    : [];
  return {
    deleted: num(p.deleted) ?? 0,
    skipped,
    undo_token: str(p.undo_token) ?? null,
    undo_ttl_s: num(p.undo_ttl_s),
  };
}

/** 筛选 → 查询参数（空值不下发；range 换算成 since epoch 秒）。 */
export function buildHistoryQuery(f: HistoryFilters, offset = 0, nowSec = Math.floor(Date.now() / 1000)): string {
  const q = new URLSearchParams();
  if (f.agentId) q.set("agent_id", f.agentId);
  if (f.teamId) q.set("team_id", f.teamId);
  if (f.source) q.set("source", f.source);
  const since = historySince(f.range, nowSec);
  if (since !== null) q.set("since", String(since));
  q.set("offset", String(Math.max(0, Math.floor(offset))));
  q.set("limit", String(HISTORY_PAGE_SIZE));
  return q.toString();
}

const RANGE_SECONDS: Record<Exclude<HistoryRange, "all">, number> = { "24h": 86_400, "7d": 7 * 86_400, "30d": 30 * 86_400 };

/** 时间范围 → since（epoch 秒）；all 返回 null（不下发）。 */
export function historySince(range: HistoryRange, nowSec: number): number | null {
  if (range === "all") return null;
  return nowSec - RANGE_SECONDS[range];
}

/** 客户端兜底过滤（服务端已筛时是恒等；mock/旧后端未筛时保证视图正确）。 */
export function filterHistory(items: SubagentHistoryItem[], f: HistoryFilters, nowSec = Math.floor(Date.now() / 1000)): SubagentHistoryItem[] {
  const since = historySince(f.range, nowSec);
  return items.filter((it) => {
    if (f.agentId && it.agent_id !== f.agentId) return false;
    if (f.teamId && it.team_id !== f.teamId) return false;
    if (f.source && it.source !== f.source) return false;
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
  return Boolean(f.agentId || f.teamId || f.source || f.range !== "all");
}

/** 撤销剩余秒数（向上取整，1..ttl；到期返回 0）。 */
export function undoRemainingSeconds(deadlineMs: number, nowMs: number): number {
  return Math.max(0, Math.ceil((deadlineMs - nowMs) / 1000));
}

/** 清理反馈（幂等）：同一操作重复提交时 deleted=0 不报错，按「已无可清理项」反馈。 */
export function cleanupFeedback(res: HistoryCleanupResult): "done" | "nothing" | "partial" {
  const partial = res.skipped.length > 0;
  if (res.deleted === 0) return partial ? "partial" : "nothing";
  return partial ? "partial" : "done";
}

export function mergeSkipped(prev: HistorySkip[], next: HistorySkip[]): HistorySkip[] {
  const seen = new Set(prev.map((s) => s.id));
  return [...prev, ...next.filter((s) => !seen.has(s.id))];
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

/** GET /api/tasks/overview/history：筛选 + 分页 + 计数 + 选项。 */
export async function getSubagentHistory(f: HistoryFilters, offset = 0): Promise<SubagentHistoryPage> {
  return getJson(`${BASE}/tasks/overview/history?${buildHistoryQuery(f, offset)}`, normalizeHistoryPage);
}

/** POST /api/tasks/overview/history/cleanup：ids 省略 = 清理筛选结果内全部已完成。 */
export async function cleanupSubagentHistory(f: HistoryFilters, ids?: string[]): Promise<HistoryCleanupResult> {
  const body: Record<string, unknown> = {};
  if (ids && ids.length > 0) body.ids = ids;
  else {
    if (f.agentId) body.agent_id = f.agentId;
    if (f.teamId) body.team_id = f.teamId;
    if (f.source) body.source = f.source;
    const since = historySince(f.range, Math.floor(Date.now() / 1000));
    if (since !== null) body.since = since;
  }
  return postJson(`${BASE}/tasks/overview/history/cleanup`, body, normalizeHistoryCleanup);
}

export async function undoCleanupSubagentHistory(undoToken: string): Promise<{ restored: number }> {
  return postJson(`${BASE}/tasks/overview/history/undo`, { undo_token: undoToken }, (r) => ({ restored: num((r as Record<string, unknown>)?.restored) ?? 0 }));
}

export async function archiveSubagentHistory(id: string): Promise<void> {
  await postJson(`${BASE}/tasks/overview/history/archive`, { id }, () => undefined);
}

/** 重新运行入口：返回新会话 id（服务端可只回 ok）。 */
export async function rerunSubagentHistory(id: string): Promise<{ ok: boolean; session_id?: string }> {
  return postJson(`${BASE}/tasks/overview/history/rerun`, { id }, (r) => {
    const p = (r ?? {}) as Record<string, unknown>;
    return { ok: p.ok !== false, session_id: str(p.session_id) };
  });
}

export async function getHistorySettings(): Promise<HistorySettings> {
  return getJson(`${BASE}/tasks/overview/history/settings`, normalizeHistorySettings);
}

export async function updateHistorySettings(patch: Partial<HistorySettings>): Promise<HistorySettings> {
  const res = await fetch(`${BASE}/tasks/overview/history/settings`, { method: "PUT", headers: H, body: JSON.stringify(patch) });
  if (!res.ok) throw new Error(`tasks/overview/history/settings ${res.status}`);
  return normalizeHistorySettings(await res.json());
}
