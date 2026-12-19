/**
 * 智能体记忆 P1 面板的纯逻辑（无 React / 无 DOM）：文案映射、提案按钮矩阵、
 * 历史多选、配置校验、跨智能体竞态守卫、错误码 → 人话。
 *
 * 组件（components/settings/memoryP1/*）只负责把这里的输出贴到 DOM；
 * 所有分支在这里用 Vitest 钉住（仓库 vitest 为 node 环境、无 DOM）。
 * 文案本地双语字典，不占用共享 next-intl catalog（与 AgentMemoryPanel 同一取舍）。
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

type Dict = Record<string, string>;
const zh: Dict = {
  // 采集模式 / 阻断
  "mode.off": "不采集", "mode.review": "先审后存", "mode.auto-save": "自动保存",
  "blocker.policy_capture_off": "记忆边界里「自动采集对话」设为不采集", "blocker.global_capture_off": "全局记忆设置里的总开关已关闭",
  "blocker.write_target_review": "写入去向是「先审」：想自动保存也会降为先审", "blocker.agent_archived": "该智能体已归档",
  "blocker.mode_hindsight": "会话使用 Hindsight 项目库：原生记忆不自动双写", "blocker.mode_off": "会话关闭了记忆",
  "blocker.team_session": "团队会话不进个人记忆", "blocker.identity_unverified": "会话未绑定本人身份",
  "blocker.legacy_unbound": "旧会话未绑定智能体",
  // 不生效原因
  "ineffective.superseded": "已被新条目取代", "ineffective.conflict": "与另一条互相矛盾，等待处理", "ineffective.archived": "已归档",
  "ineffective.legacy_unparsed": "旧文件无法解析", "ineffective.budget": "超出本次注入预算", "ineffective.memory_off": "会话关闭了记忆",
  "ineffective.not_injected_mode": "会话模式不注入原生记忆", "ineffective.policy_read_private_off": "记忆边界里关闭了「读取本人私有记忆」",
  "ineffective.team_no_grant": "团队未获授权读取", "ineffective.identity_denied": "会话身份未通过核验",
  // 类别 / 状态
  "kind.fact": "事实", "kind.preference": "偏好", "kind.constraint": "约束", "kind.decision": "决策", "kind.correction": "纠正",
  "state.effective": "生效中", "state.superseded": "已取代", "state.conflict": "冲突", "state.archived": "已归档",
  "pkind.new": "新记忆", "pkind.duplicate": "重复", "pkind.conflict": "与现有记忆冲突", "pkind.correction": "纠正现有记忆",
  "trigger.chat": "聊天中记住", "trigger.history": "从历史提炼", "trigger.idle": "空闲自动提炼", "trigger.archive": "会话归档提炼", "trigger.pool": "从样本池提炼",
  "action.capture": "记住", "action.propose": "生成提案", "action.accept": "接受", "action.reject": "拒绝", "action.merge": "合并",
  "action.supersede": "取代", "action.edit": "编辑", "action.pin": "置顶", "action.archive": "归档", "action.restore": "恢复",
  "action.delete": "删除", "action.import_hindsight": "从 Hindsight 导入", "action.distill": "提炼",
  "idle.disabled": "空闲自动提炼已关闭", "idle.not_due": "未到空闲时间", "idle.running": "有会话正在运行", "idle.pool_too_small": "样本不足（至少 3 条）",
  "idle.distill_in_progress": "已有提炼在进行", "idle.draft_pending": "样本已是待审草稿，处理后再自动提炼",
  "skipped_sessions": "有 {n} 个会话未提炼（会话记忆关闭 / Hindsight 模式 / 读取失败）",
  "hindsight.connected": "已连接", "hindsight.missing": "项目库不存在", "hindsight.unavailable": "不可达", "hindsight.invalid_config": "配置无效",
  "skip.model_unavailable": "模型不可用，没有产生提案", "skip.nothing_extracted": "没有提炼出可记忆的内容", "skip.too_few_samples": "样本不足（至少 3 条），未运行提炼",
  "skip.distill_in_progress": "已有提炼在进行，请稍后",
  "err.capture_off": "采集已关闭：请在上方「自动采集对话」或全局记忆设置里打开", "err.memory_off": "这个会话关闭了记忆",
  "err.agent_not_found": "智能体不存在", "err.session_not_found": "会话不存在或不属于本人", "err.turn_not_found": "找不到那条消息",
  "err.entry_not_found": "条目已不存在", "err.proposal_not_found": "提案已被处理", "err.revision_conflict": "已被其他窗口修改，已刷新为最新版本，未覆盖",
  "err.memory_changed": "记忆在审核期间被修改，已刷新；确认无误后可勾选「强制」重试", "err.entry_deleted": "条目已被删除",
  "err.invalid_config": "配置值不合法", "err.invalid_text": "正文须为 1..4000 字", "err.content_required": "缺少正文", "err.empty_selection": "请先选择会话",
  "err.too_many_sessions": "一次最多选择的会话数超限", "err.distill_in_progress": "已有提炼在进行，请稍后再试", "err.nothing_to_distill": "样本池为空",
  "err.invalid_if_match": "版本号格式不正确", "err.hindsight_unavailable": "Hindsight 项目库不可用", "err.confirm_required": "需要确认",
  "err.identity_denied": "会话身份未通过核验", "err.not_personal_session": "团队会话不能用于个人记忆",
  "err.http_error": "请求失败", "err.network": "无法连接到本地服务",
};
const en: Dict = {
  "mode.off": "Off", "mode.review": "Review first", "mode.auto-save": "Auto-save",
  "blocker.policy_capture_off": "\"Capture turns\" is set to off in Memory boundaries", "blocker.global_capture_off": "The global memory switch is off",
  "blocker.write_target_review": "Write target is \"review\": auto-save is downgraded to review", "blocker.agent_archived": "This agent is archived",
  "blocker.mode_hindsight": "Session uses a Hindsight bank: native memory is never auto-duplicated", "blocker.mode_off": "Memory is off for this session",
  "blocker.team_session": "Team sessions never feed personal memory", "blocker.identity_unverified": "Session is not bound to your identity",
  "blocker.legacy_unbound": "Legacy session is not bound to an agent",
  "ineffective.superseded": "Superseded by a newer entry", "ineffective.conflict": "Conflicts with another entry; needs review", "ineffective.archived": "Archived",
  "ineffective.legacy_unparsed": "Legacy file could not be parsed", "ineffective.budget": "Over this turn's injection budget", "ineffective.memory_off": "Memory is off for this session",
  "ineffective.not_injected_mode": "Session mode does not inject native memory", "ineffective.policy_read_private_off": "\"Read this agent's private memory\" is off",
  "ineffective.team_no_grant": "Team has no grant to read", "ineffective.identity_denied": "Session identity was denied",
  "kind.fact": "Fact", "kind.preference": "Preference", "kind.constraint": "Constraint", "kind.decision": "Decision", "kind.correction": "Correction",
  "state.effective": "Effective", "state.superseded": "Superseded", "state.conflict": "Conflict", "state.archived": "Archived",
  "pkind.new": "New memory", "pkind.duplicate": "Duplicate", "pkind.conflict": "Conflicts with an existing memory", "pkind.correction": "Corrects an existing memory",
  "trigger.chat": "Remembered in chat", "trigger.history": "Distilled from history", "trigger.idle": "Idle auto-distill", "trigger.archive": "Archive distill", "trigger.pool": "Distilled from the sample pool",
  "action.capture": "Remember", "action.propose": "Propose", "action.accept": "Accept", "action.reject": "Reject", "action.merge": "Merge",
  "action.supersede": "Supersede", "action.edit": "Edit", "action.pin": "Pin", "action.archive": "Archive", "action.restore": "Restore",
  "action.delete": "Delete", "action.import_hindsight": "Import from Hindsight", "action.distill": "Distill",
  "idle.disabled": "Idle auto-distill is off", "idle.not_due": "Not due yet", "idle.running": "A session is running", "idle.pool_too_small": "Not enough samples (need 3)",
  "idle.distill_in_progress": "A distill is already running", "idle.draft_pending": "These samples are already a pending draft; handle it first",
  "skipped_sessions": "{n} session(s) were skipped (memory off / Hindsight mode / unreadable)",
  "hindsight.connected": "Connected", "hindsight.missing": "Bank missing", "hindsight.unavailable": "Unavailable", "hindsight.invalid_config": "Invalid config",
  "skip.model_unavailable": "Model unavailable; nothing proposed", "skip.nothing_extracted": "Nothing worth remembering was extracted", "skip.too_few_samples": "Not enough samples (need 3); distill not run",
  "skip.distill_in_progress": "A distill is already running; try again later",
  "err.capture_off": "Capture is off: turn on \"Capture turns\" above or the global memory switch", "err.memory_off": "Memory is off for this session",
  "err.agent_not_found": "Agent not found", "err.session_not_found": "Session not found or not yours", "err.turn_not_found": "That message was not found",
  "err.entry_not_found": "Entry no longer exists", "err.proposal_not_found": "Proposal was already handled", "err.revision_conflict": "Changed in another window; refreshed to the latest, nothing overwritten",
  "err.memory_changed": "Memory changed during review; refreshed. Tick \"force\" to retry once verified", "err.entry_deleted": "Entry was deleted",
  "err.invalid_config": "Invalid config value", "err.invalid_text": "Text must be 1..4000 characters", "err.content_required": "Text is required", "err.empty_selection": "Select sessions first",
  "err.too_many_sessions": "Too many sessions selected for one run", "err.distill_in_progress": "A distill is already running; try again later", "err.nothing_to_distill": "Sample pool is empty",
  "err.invalid_if_match": "Malformed version header", "err.hindsight_unavailable": "Hindsight bank unavailable", "err.confirm_required": "Confirmation required",
  "err.identity_denied": "Session identity was denied", "err.not_personal_session": "Team sessions cannot feed personal memory",
  "err.http_error": "Request failed", "err.network": "Cannot reach the local service",
};

export type Lang = "zh" | "en";
export const langOf = (locale: string | undefined): Lang => (locale === "en" ? "en" : "zh");

function pick(lang: Lang, key: string): string {
  return (lang === "en" ? en : zh)[key] ?? key;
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
  const head = lang === "en" ? `${r.samples} samples → ${n} proposal${n === 1 ? "" : "s"}` : `${r.samples} 条样本 → ${n} 条提案`;
  return [head, ...parts].join(lang === "en" ? " · " : " · ") + (r.reused ? (lang === "en" ? " · reused earlier run" : " · 复用上次运行结果") : "") + tail;
}

export function errorText(err: unknown, lang: Lang): string {
  if (typeof err === "object" && err !== null && "code" in err && "status" in err) {
    const e = err as { status: number; code?: string };
    if (e.status === 0) return pick(lang, "err.network");
    const key = `err.${e.code}`;
    if (e.code && key in zh) return pick(lang, key);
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