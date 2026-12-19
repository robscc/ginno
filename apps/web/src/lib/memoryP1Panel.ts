/**
 * 智能体记忆 P1 面板的纯逻辑（无 React / 无 DOM）：文案映射、提案按钮矩阵、
 * 历史多选、配置校验、跨智能体竞态守卫、错误码 → 人话。
 *
 * 组件（components/settings/memoryP1/*）只负责把这里的输出贴到 DOM；
 * 所有分支在这里用 Vitest 钉住（仓库 vitest 为 node 环境、无 DOM）。
 * 文案使用 messages 下的 memoryP1 语言包。
 */
import {
  INEFFECTIVE_REASONS,
  type CaptureBlocker,
  type CaptureMode,
  type ChangeAction,
  type DistillResult,
  type FactKind,
  type FactStatus,
  type FactState,
  type HistorySession,
  type IneffectiveReason,
  type Proposal,
  type ProposalAction,
  type ProposalKind,
  type MemoryP1ErrorCode,
} from "@/lib/api/memoryP1";

import enCatalog from "../../messages/en/memoryP1.json";
import zhCatalog from "../../messages/zh-CN/memoryP1.json";

export const memoryCatalog = { en: enCatalog.memoryP1, zh: zhCatalog.memoryP1 };

export type Lang = "zh" | "en";
export const langOf = (locale: string | undefined): Lang => (locale === "en" ? "en" : "zh");

function pick(lang: Lang, key: string): string {
  const values: Record<string, string> = memoryCatalog[lang].values;
  return values[key.replaceAll(".", "_")] ?? key;
}

export const captureModeLabel = (mode: CaptureMode, lang: Lang) => pick(lang, `mode.${mode}`);
export const blockerLabel = (blocker: CaptureBlocker, lang: Lang) => (blocker ? pick(lang, `blocker.${blocker}`) : "");
export const ineffectiveReasonLabel = (reason: string, lang: Lang) => pick(lang, `ineffective.${reason}`);
export const factKindLabel = (kind: FactKind, lang: Lang) => pick(lang, `kind.${kind}`);
export const factStateLabel = (state: FactState, lang: Lang) => pick(lang, `state.${state}`);
export const proposalKindLabel = (kind: ProposalKind, lang: Lang) => pick(lang, `pkind.${kind}`);
export const changeActionLabel = (action: ChangeAction, lang: Lang) => pick(lang, `action.${action}`);
export const idleBlockedLabel = (blocked: string, lang: Lang) => (blocked ? pick(lang, `idle.${blocked}`) : "");
export const hindsightStateLabel = (state: string, lang: Lang) => pick(lang, `hindsight.${state}`);
export const distillSkipLabel = (skipped: NonNullable<DistillResult["skipped"]>, lang: Lang) => (skipped ? pick(lang, `skip.${skipped}`) : "");

/** 提案卡上能点的按钮：duplicate 服务端已自动拒绝、不会出现在待审列表，这里也不给任何按钮。
 *  conflict / correction 必须人工处理：给「取代」+「拒绝」+「合并」；new 给「接受」+「拒绝」+「合并」。 */
export function proposalButtons(kind: ProposalKind): ProposalAction[] {
  if (kind === "new") return ["accept", "reject", "merge"];
  if (kind === "conflict" || kind === "correction") return ["supersede", "reject", "merge"];
  return [];
}

/** 待审提案按 kind 计数（冲突单独计，供状态卡 data-conflict 对账） */
export function countProposals(proposals: Proposal[]): Record<ProposalKind, number> {
  const out: Record<ProposalKind, number> = { new: 0, duplicate: 0, conflict: 0, correction: 0 };
  for (const p of proposals) if (p.status === "pending") out[p.kind] += 1;
  return out;
}

// ---- 历史多选 ----

/** 可选入提炼的会话：无会话级阻断且有回合（``turns`` 为 null = 未统计，按「可能有」放行，
 * 服务端会对没有有效回合的会话如实返回 too_few_samples / 跳过） */
export function distillableSessions(sessions: HistorySession[]): HistorySession[] {
  return sessions.filter((s) => s.capture_blocker === "" && s.turns !== 0);
}

export function toggleId(set: ReadonlySet<string>, id: string, cap: number): Set<string> {
  const next = new Set(set);
  if (next.has(id)) next.delete(id);
  else if (next.size < cap) next.add(id);
  return next;
}

/** 全选可见（只选可提炼的；不超过上限） */
export function selectVisible(visible: HistorySession[], cap: number): Set<string> {
  return new Set(distillableSessions(visible).map((s) => s.session_id).slice(0, cap));
}

export function selectedSessionIds(set: ReadonlySet<string>): string[] {
  return [...set];
}

// ---- 配置校验 ----

export const IDLE_MINUTES_MIN = 5;
export const IDLE_MINUTES_MAX = 1440;

/** 输入框文本 → 合法分钟数；非整数/越界 → null（按钮禁用，不发请求） */
export function parseIdleMinutes(raw: string): number | null {
  if (!/^\d+$/.test(raw.trim())) return null;
  const n = Number(raw.trim());
  return n >= IDLE_MINUTES_MIN && n <= IDLE_MINUTES_MAX ? n : null;
}

export function parseArchiveDays(raw: string): number | null {
  if (!/^\d+$/.test(raw.trim())) return null;
  return Number(raw.trim());
}

// ---- 跨智能体竞态守卫 ----

/** 每次发起加载领一个序号；回来时序号不是最新 → 结果丢弃（切换 agent 后旧响应不得落地）。 */
export interface RequestGuard { begin(): number; isCurrent(token: number): boolean; latest(): number }
export function createRequestGuard(): RequestGuard {
  let seq = 0;
  return {
    begin: () => ++seq,
    isCurrent: (token) => token === seq,
    latest: () => seq,
  };
}

/** memory.changed 事件是否属于当前面板：带 agent_id 且不同 → 忽略；没带 agent_id（旧 payload）→ 刷新 */
export function eventConcernsAgent(detail: unknown, agentId: string): boolean {
  const d = (detail ?? {}) as { agent_id?: unknown };
  return typeof d.agent_id !== "string" || d.agent_id === agentId;
}

// ---- 时间 ----

export function formatEpoch(sec: number | null | undefined, locale: string): string {
  if (!sec) return "";
  try {
    return new Date(sec * 1000).toLocaleString(locale === "en" ? "en-US" : "zh-CN", { dateStyle: "medium", timeStyle: "short" });
  } catch {
    return new Date(sec * 1000).toISOString();
  }
}

/** 距 due_at 的剩余分钟（向上取整，最小 1）；已到期或无 due_at → null */
export function minutesUntil(dueAt: number | null | undefined, now: number): number | null {
  if (!dueAt || dueAt <= now) return null;
  return Math.max(1, Math.ceil((dueAt - now) / 60));
}

// ---- 结果 / 错误 → 人话 ----

export function distillSummary(r: DistillResult, lang: Lang): string {
  const skippedSessions = (r.skipped_session_ids ?? []).length;
  const tail = skippedSessions ? ` · ${pick(lang, "skipped_sessions").replace("{n}", String(skippedSessions))}` : "";
  if (r.skipped) return distillSkipLabel(r.skipped, lang) + tail;
  const counts = countProposals(r.proposals);
  const n = counts.new + counts.conflict + counts.correction;
  const parts: string[] = [];
  const fmt = (k: ProposalKind) => `${proposalKindLabel(k, lang)} ${counts[k]}`;
  for (const k of ["conflict", "correction", "new"] as const) if (counts[k]) parts.push(fmt(k));
  const head = pick(lang, n === 1 ? "summaryOne" : "summaryMany")
    .replace("{samples}", String(r.samples)).replace("{n}", String(n));
  if (r.reused) parts.push(pick(lang, "reused"));
  return [head, ...parts].join(" · ") + tail;
}

export function errorText(err: unknown, lang: Lang): string {
  if (typeof err === "object" && err !== null && "code" in err && "status" in err) {
    const e = err as { status: number; code?: string };
    if (e.status === 0) return pick(lang, "err.network");
    const key = `err.${e.code}`;
    if (e.code && key.replaceAll(".", "_") in memoryCatalog[lang].values) return pick(lang, key);
    return pick(lang, "err.http_error");
  }
  if (err instanceof Error && err.message) return err.message;
  return pick(lang, "err.http_error");
}

export function isCode(err: unknown, ...codes: MemoryP1ErrorCode[]): boolean {
  const code = (err as { code?: string } | null | undefined)?.code;
  return typeof code === "string" && codes.includes(code as MemoryP1ErrorCode);
}

/** 既有条目列表 + 契约枚举 → 不生效原因全集（0 也出现，顺序跟契约） */
export function reasonRows(reasons: FactStatus["reasons"]): Array<{ reason: IneffectiveReason; count: number }> {
  const byReason = new Map(reasons.map((r) => [r.reason, r.count]));
  return INEFFECTIVE_REASONS.map((reason) => ({ reason, count: byReason.get(reason) ?? 0 }));
}