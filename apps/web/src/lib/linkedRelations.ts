/**
 * 会话关联面板的纯逻辑（LinkedSessionsChip 的可测部分）。
 *
 * LinkedSessionsChip 只负责渲染与请求；状态语义、可用动作判定、操作结果
 * 文案键全部在这里，便于 node 环境单测（仓库不装 jsdom，渲染层由
 * packaged UI e2e 覆盖）。后端口径见 session_links.py / registry.project_status。
 */
import type { SessionRelation, SessionSubscription, SubscriptionWant } from "./api/sessions";

/** 与 runtime worker_bus.registry.project_status 的返回值逐一对齐。 */
export const LIVE_STATUSES = [
  "working", "waiting", "idle", "done", "failed", "stopped", "stale", "unknown", "missing",
] as const;
export type LiveStatus = (typeof LIVE_STATUSES)[number];

/** registry.STALE = "stale"：登记在跑但执行器已退出/重启后无法确认完成。不是丢失。 */
export const STALE: LiveStatus = "stale";

/** live_status 的运行时收敛：后端新增枚举或旧 sidecar 缺枚举时不会落进「已丢失」。 */
export function toLiveStatus(value: unknown): LiveStatus {
  return (LIVE_STATUSES as readonly string[]).includes(value as string) ? (value as LiveStatus) : "unknown";
}

/** 状态点语义色（主题感知的 --st-* 变量，与定时任务/状态位同源）。 */
export const DOT: Record<LiveStatus, string> = {
  working: "var(--st-running)",
  waiting: "var(--st-missed)",
  done: "var(--st-ok)",
  failed: "var(--st-error)",
  stopped: "var(--st-error)",
  stale: "var(--st-missed)",
  idle: "var(--st-skipped)",
  unknown: "var(--st-skipped)",
  missing: "var(--st-skipped)",
};

/** 有终态语义、可「任务结束时回传」的会话类型（与 runtime TASK_TYPES 同口径）。 */
export const TASK_TYPES: ReadonlySet<string> = new Set(["subagent", "delegation", "scheduled", "team-member"]);

export const isLive = (s: LiveStatus) => s === "working" || s === "waiting";

export function fmtAgo(updated: number | null, now = Date.now()): string {
  if (!updated) return "";
  const s = Math.max(0, Math.floor(now / 1000 - updated));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h) return `${h}h`;
  if (m) return `${m}m`;
  return `${s}s`;
}

export function isChannel(s: { type?: string }) {
  return (s.type ?? "").startsWith("channel");
}

/** 可以成为订阅对象：不是自己、不是渠道会话。 */
export function subscribable(s: { id: string; type?: string }, sessionId: string) {
  return s.id !== sessionId && !isChannel(s);
}

/** 面板摘要：「关联 N · 我订阅的 N · 运行中 N」里的三个数。 */
export function summarize(rows: SessionRelation[]) {
  return {
    total: rows.length,
    subscribed: rows.filter((r) => r.watching).length,
    live: rows.filter((r) => isLive(toLiveStatus(r.live_status))).length,
    /** 失效订阅标记（不计入订阅数）与可清理的失效记录数。 */
    stale: rows.filter((r) => r.stale_watch && !r.watching).length,
    orphan: rows.filter((r) => r.actions.includes("orphan")).length,
  };
}

/**
 * 关系行为什么没有（或只有部分）操作按钮——返回 i18n 键（shell.links.reason.*），
 * 一切正常时返回 null。优先级：无法核实 > 当前会话只读 > 失效记录 > 渠道/同步副本
 * （只读）> 没有可解除的关系。
 */
export type RowReason =
  | "unverified" | "ownerReadonly" | "missing" | "orphan" | "channel" | "readonly" | "noActions" | "staleWatch";
export function rowReason(m: SessionRelation, sessionId: string, ownerLocked = false): RowReason | null {
  if (m.state === "unavailable") return "unverified";
  if (ownerLocked) return "ownerReadonly";
  if (m.state === "missing") return m.actions.includes("orphan") ? "orphan" : "missing";
  if (m.readonly) return isChannel(m) ? "channel" : "readonly";
  if (m.actions.length === 0) return "noActions";
  if (m.stale_watch && !m.watching && !m.actions.some((a) => a !== "watching")) return "staleWatch";
  return null;
}

/**
 * 从行集合推断「当前会话本身只读」：后端把 owner 锁传播到每一行（readonly=True
 * 且 actions=[]），而渠道/同步副本的只读只落在对方那一行。全部行都被锁且没有任何
 * 一行是渠道会话时，视为当前会话只读。
 */
export function ownerIsLocked(rows: SessionRelation[]) {
  return rows.length > 0 && rows.every((r) => r.readonly && r.actions.length === 0 && !isChannel(r) && r.state !== "missing");
}

/** 停止接口的返回（POST /api/sessions/{id}/stop → 202）。stopped 恒为 true，mode 才说明做了什么。
 *  mode=stale：执行器已失联，没有进程可停，后端改为清掉失联标记（cleared）。 */
export interface StopResult {
  stopped: boolean;
  mode?: string;
  cleared?: string[];
}

/**
 * 停止任务的结果判定——`stopped: true` 只代表请求被受理（后端 idle 也返回 true），
 * 不能据此显示成功。依据：① 后端明确的 mode；② 写后刷新到的实际 live_status。
 * 返回 i18n 键（shell.links.stop.*），传入 title 渲染。
 */
export type StopOutcome = "settled" | "requested" | "idle" | "refused" | "unverified" | "cleared";
export function stopOutcome(
  r: StopResult | null | undefined,
  after: Pick<SessionRelation, "live_status"> | null | undefined,
): StopOutcome {
  if (!r?.stopped) return "refused";
  // 失联收尾：清标记后的状态通常是 unknown（进程里没加载），不能按「无法确认」报。
  if (r.mode === "stale") return r.cleared?.length ? "cleared" : "unverified";
  const now = after ? toLiveStatus(after.live_status) : null;
  const settled = now === "stopped" || now === "done" || now === "failed";
  if (settled) return "settled";
  if (now === null || now === "unknown") return r.mode && r.mode !== "idle" ? "requested" : "unverified";
  if (isLive(now) || now === "stale") return "requested";
  if (r.mode === "idle") return "idle";
  // 已不在运行（idle）但后端称执行了停止：按请求已受理表述，不冒充已验证的终态。
  return "requested";
}

/** 是否提供「停止任务」：可写、运行/等待/失联中的、我订阅或我派活的对象。 */
export function canStop(m: SessionRelation) {
  const s = toLiveStatus(m.live_status);
  return m.state === "available" && !m.readonly && (isLive(s) || s === "stale") && (m.watching || m.assigned);
}

/** 撤销：只有「取消订阅」可以原样恢复（按原回传方式重新登记）。 */
export function undoable(action: string): action is "watching" {
  return action === "watching";
}

export function wantsOf(modes: Pick<SessionSubscription, "want">[]): SubscriptionWant[] {
  return (["digest", "terminal"] as const).filter((w) => modes.some((s) => s.want === w));
}

export const modeKey = (want: SubscriptionWant) => (want === "terminal" ? "links.mode.terminal" : "links.mode.digest");
