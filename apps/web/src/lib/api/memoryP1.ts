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
export type DistillTrigger = "chat" | "history" | "idle" | "archive" | "pool";
/** 实际采集模式（effective_policy.capture_mode）：策略 × 全局开关推导后的真实行为 */
export type CaptureMode = "off" | "review" | "auto-save";
/** 采集被压低/阻断的原因；"" = 无阻断。前四个 agent 级，后五个会话级 */
export type CaptureBlocker =
  | "" | "policy_capture_off" | "global_capture_off" | "write_target_review" | "agent_archived"
  | "mode_hindsight" | "mode_off" | "team_session" | "identity_unverified" | "legacy_unbound";
/** 为什么没有进入提示词（注入清单 skipped.reason 与面板逐条原因共用） */
export type IneffectiveReason =
  | "superseded" | "conflict" | "archived" | "legacy_unparsed" | "budget"
  | "memory_off" | "not_injected_mode" | "policy_read_private_off" | "team_no_grant" | "identity_denied";
/** 变更记录动作 = 事件 memory.changed 的 reason */
export type ChangeAction =
  | "capture" | "propose" | "accept" | "reject" | "merge" | "supersede"
  | "edit" | "pin" | "archive" | "restore" | "delete" | "import_hindsight" | "distill";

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
    /** 不提炼的原因：disabled | not_due | running | pool_too_small | distill_in_progress */
    blocked: "" | "disabled" | "not_due" | "running" | "pool_too_small" | "distill_in_progress";
  };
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
  /** 自动提炼提取的类别 */
  auto_kinds: FactKind[];
}

/** 设置页「从本人历史提炼」里可选的会话 */
export interface HistorySession {
  session_id: string;
  title: string;
  project_slug: string;
  updated: number;
  turns: number;
  archived: boolean;
  memory_mode: "native" | "hindsight" | "off";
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
  | { ok: true; target: "agent"; entry: MemoryFact; request_id: string | null }
  | { ok: true; target: "review"; proposals: Proposal[]; fallback: boolean; request_id: string | null }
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
  | "revision_conflict" | "memory_changed" | "entry_deleted";
