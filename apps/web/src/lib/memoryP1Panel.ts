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
  type ChangeRecord,
  type DistillResult,
  type DistillTrigger,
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

import type { MemoryPolicy } from "@/lib/api/agentMemory";

import enCatalog from "../../messages/en/memoryP1.json";
import zhCatalog from "../../messages/zh-CN/memoryP1.json";

export const memoryCatalog = { en: enCatalog.memoryP1, zh: zhCatalog.memoryP1 };

export type Lang = "zh" | "en";
export const langOf = (locale: string | undefined): Lang => (locale === "en" ? "en" : "zh");

function pick(lang: Lang, key: string): string {
  const values: Record<string, string> = memoryCatalog[lang].values;
  return values[key.replaceAll(".", "_")] ?? key;
}

function pickPanel(lang: Lang, key: string): string {
  const values: Record<string, string> = memoryCatalog[lang].panel;
  return values[key] ?? key;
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

export const triggerLabel = (trigger: DistillTrigger | "" | null | undefined, lang: Lang) => (trigger ? pick(lang, `trigger.${trigger}`) : "");

// ---- 全自动记忆开关（复用 capture=auto-save × write_target=agent）----

/** 开：两字段同时写成全自动。其余字段（读取 / 团队 / Hindsight）原样不动 */
export const AUTO_MEMORY_ON: Pick<MemoryPolicy, "capture" | "write_target"> = { capture: "auto-save", write_target: "agent" };
/** 关：回到先审（被动采集 → 待审）。「仅显式」「不采集」仍在上方「记忆边界」里单独选 */
export const AUTO_MEMORY_OFF: Pick<MemoryPolicy, "capture" | "write_target"> = { capture: "auto", write_target: "review" };

export const isAutoMemoryOn = (policy: Partial<MemoryPolicy> | null | undefined): boolean =>
  policy?.capture === AUTO_MEMORY_ON.capture && policy?.write_target === AUTO_MEMORY_ON.write_target;

/** 开关翻转后要保存的字段：只有 capture / write_target 两个键，一次 PUT 直接保存 */
export function autoMemoryFields(on: boolean): Pick<MemoryPolicy, "capture" | "write_target"> {
  return on ? { ...AUTO_MEMORY_ON } : { ...AUTO_MEMORY_OFF };
}

/** 撤销请求的幂等键（服务端按 (change_id, request_id) 去重） */
export function newUndoRequestId(): string {
  const uuid = typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `undo_${uuid.replace(/-/g, "")}`;
}

export interface AutoEffective {
  /** 真实模式：策略 × 全局开关 × 归档推导后的 capture_mode */
  mode: CaptureMode;
  modeText: string;
  /** 开关开着但实际不保存 / 被降级时的原因；"" = 与开关一致 */
  blocker: CaptureBlocker;
  blockerText: string;
  /** 开关与真实模式是否一致（不一致 = 开了但没生效） */
  mismatch: boolean;
}

/** 「显示真实模式」：开关状态 vs 服务端 effective_policy。auto-save 才算全自动生效；其余一律 mismatch */
export function autoEffective(status: Pick<FactStatus, "policy"> | null | undefined, lang: Lang): AutoEffective {
  const policy = status?.policy;
  const mode: CaptureMode = policy?.capture_mode ?? "off";
  const blocker: CaptureBlocker = policy?.blocker ?? "";
  return {
    mode,
    modeText: policy ? (mode === "review" && policy.policy.capture === "review" ? pickPanel(lang, "explicit") : captureModeLabel(mode, lang)) : "",
    blocker,
    blockerText: blocker ? blockerLabel(blocker, lang) : "",
    mismatch: !policy || mode !== "auto-save",
  };
}

/** P1 提炼运行里属于「后台自动」的触发（与契约 auto_triggers 一致）；pool = 用户点的手动提炼 */
export const AUTO_TRIGGERS: readonly DistillTrigger[] = ["idle", "archive"];
export const isAutoTrigger = (trigger: DistillTrigger | "" | null | undefined): boolean =>
  !!trigger && AUTO_TRIGGERS.includes(trigger);

// ---- 变更记录：后台自动 vs 手动 ----

/** 后台自动的记录（auto_saved / undo_auto_saved，或 trigger=automatic） */
export const isAutomaticChange = (c: Pick<ChangeRecord, "action" | "trigger">): boolean =>
  c.action === "auto_saved" || c.action === "undo_auto_saved" || c.trigger === "automatic";

/** 「后台自动」标签：只给全自动落库 / 撤销记录（trigger=automatic）；其余记录（含后台提炼产出的 propose）不贴标签，不猜 */
export function changeOriginLabel(c: Pick<ChangeRecord, "action" | "trigger">, lang: Lang): string {
  if (c.trigger === "automatic" || c.action === "auto_saved" || c.action === "undo_auto_saved") return pickPanel(lang, "originAuto");
  return "";
}

/** 一条 auto_saved 记录是否还能撤销：有落库条目，且还没有对应的撤销记录
 *  （撤销记录 action=undo_auto_saved、undo_of 指回原记录；条目被用户改过时服务端会拒绝并提示，这里不预判） */
export function canUndoAutoSaved(c: ChangeRecord, all: ChangeRecord[]): boolean {
  if (c.action !== "auto_saved" || !((c.entry_ids ?? []).length || c.entry_id)) return false;
  return !all.some((r) => r.action === "undo_auto_saved" && r.undo_of === c.id);
}

/** 一条 auto_saved 记录 = 一个落库条目（撤销以条目为单位）。服务端每条记录 saved_count=1 / pending_count=0，
 *  整批的待审条数由 auto_saved 事件带（聊天通知里显示）；兼容早期「一次运行一条记录」的 saved_count>1 写法。 */
export const changeAutoSavedText = (c: Pick<ChangeRecord, "saved_count" | "pending_count">, lang: Lang): string => {
  const saved = c.saved_count ?? 0;
  const pending = c.pending_count ?? 0;
  if (saved <= 1 && pending === 0) return pickPanel(lang, "changeAutoSavedOne");
  return pickPanel(lang, "changeAutoSaved").replace("{saved}", String(saved)).replace("{pending}", String(pending));
};

// ---- 聊天通知：auto_saved 事件 → 简短通知，跨会话按 (agent, run) 去重 ----

export interface AutoSavedEvent { agent_id?: unknown; action?: unknown; run_id?: unknown; saved_count?: unknown; pending_count?: unknown }

/** 去重键：同一智能体的同一次后台运行，在所有会话 / 窗口里只提示一次；别的智能体的运行返回 null（会话隔离） */
export function autoSavedNoticeKey(ev: Partial<AutoSavedEvent>, agentId: string | null | undefined): string | null {
  if (!agentId || ev.agent_id !== agentId || ev.action !== "auto_saved") return null;
  const run = typeof ev.run_id === "string" ? ev.run_id : "";
  if (!run) return null;
  return `memory-auto-saved:${agentId}:${run}`;
}

/** 通知文案的 key：有待审项时带上待审条数 */
export function autoSavedNoticeKeyText(ev: Partial<AutoSavedEvent>): { key: "autoSaved" | "autoSavedPending"; count: number; pending: number } {
  const count = typeof ev.saved_count === "number" ? ev.saved_count : 0;
  const pending = typeof ev.pending_count === "number" ? ev.pending_count : 0;
  return pending > 0 ? { key: "autoSavedPending", count, pending } : { key: "autoSaved", count, pending };
}

const claimedAutoSaved = new Set<string>();
/** 跨会话去重：同一去重键只在第一次见到时返回 true（之后 / 切到同智能体的别的会话再来同一事件 → false）。
 *  进程内保留最近 200 个键；通知中心另按 dedupeKey 刷新同一条。 */
export function claimAutoSavedNotice(key: string | null): boolean {
  if (!key || claimedAutoSaved.has(key)) return false;
  claimedAutoSaved.add(key);
  if (claimedAutoSaved.size > 200) claimedAutoSaved.delete(claimedAutoSaved.values().next().value as string);
  return true;
}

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