import type { ExchangeFields } from "../types";

// ---- 任务清单编排（subagent-plan-orchestration-design.md §2，2026-10-12）----
// REST GET /sessions/{sid}/plans 与 WS 帧 plan.updated 共用的清单快照。
export type PlanItemStatus =
  | "pending"
  | "blocked"
  | "running"
  | "done"
  | "failed"
  | "stopped";

export interface PlanItem extends ExchangeFields {
  item_id: string;
  goal: string;
  constraints?: string;
  acceptance?: string;
  agent_type?: string;
  /** "ginno"（默认内部子代理）或委托后端名（claude-code/codex/pi/dsh） */
  backend?: string;
  /** delegation 专用："read-only"（默认）| "edit" */
  mode?: string;
  depends_on?: string[];
  status: PlanItemStatus;
  /** spawn 后回填；点条目跳该子会话 */
  child_session_id?: string | null;
  attempts?: number;
  result_summary?: string;
  error?: string;
  settled_at?: number;
}

export type PlanStatus = "pending_confirm" | "active" | "completed" | "cancelled";

export interface Plan {
  plan_id: string;
  session_id: string;
  project_slug?: string;
  title: string;
  status: PlanStatus;
  version?: number;
  created?: number;
  updated?: number;
  /** "agent"（工具建单）| "user"（split 路径） */
  author?: string;
  items: PlanItem[];
}

// ---- AgentTeam (agent-team-design.md §3) ----

/** 成员语义态（§3.3）。herdr 五态 + Ginno 的 waiting/error。
 *  注意 status(语义) 与 status_detail(展示) 严格分离（§3.4）——detail 只渲染，
 *  绝不参与任何逻辑判断。 */
export type TeamMemberStatus =
  | "idle"
  | "working"
  | "blocked"
  | "waiting"
  | "done"
  | "unknown"
  | "error";

/** 成员面板 / 总览卡的一行（teams.status.member_row 的镜像）。 */
export interface TeamMemberRow {
  instance_id: string;
  agent_id: string;
  display_name: string;
  /** v1.3 P08-02：群内标签「昵称 ·短ID」——同身份多实例靠它区分（候选 / 署名）。 */
  label?: string;
  short_id?: string;
  /** P08：职责（仅展示 / 自由模式建议响应者）。 */
  duty?: string;
  /** P14：团队收紧项（fnmatch 模式；空 = 不额外收紧）。只会收紧，不放大。 */
  restrict_tools?: string[];
  deny_tools?: string[];
  /** 活跃会话（投递/状态/工作台默认目标）。 */
  session_id: string;
  /** 全部会话（P2 多会话，2026-10-13）：换会话 = 换上下文，编制不动。
   *  P1 存量成员为空数组，前端回退 [session_id]。 */
  session_ids?: string[];
  /** 活跃会话的模型（总览状态卡展示）。 */
  model?: string;
  role: "leader" | "member";
  machine: string;
  status: TeamMemberStatus;
  /** 纯展示文本（§3.4）：如「正在跑 pytest」「等待权限确认」。 */
  status_detail: string;
  last_active: number;
  elapsed_s: number;
  /** status === "done"（完成未读，§3.3 收件箱语义）。 */
  unread: boolean;
  /** 实例记忆 notes.md 非空（§5.4）——「📝 实例记忆」chip 的有无判据。 */
  has_notes?: boolean;
}

/** 状态上卷摘要（§5.3.1）。needs_action 是「该不该打扰用户」的判据——
 *  只有 blocked 与 done_unread 为真（working 止于团队行，不冒泡到 Dock）。 */
export interface TeamRollup {
  status: TeamMemberStatus;
  counts: Record<string, number>;
  total: number;
  working: number;
  blocked: number;
  done_unread: number;
  needs_action: boolean;
}

/** 团队编制 + 成员行 + 上卷（teams.status.team_payload 的镜像）。 */
/** v1.3 P09 交流模式：空串 = 旧群（负责人路由 / 无负责人广播）。 */
export type TeamMode = "" | "mention" | "moderator" | "free";

export type TeamTopicState = "active" | "paused" | "stopped";

/** 一条投递的回执（逐人三态 + 停止/排队）。 */
export interface TopicDelivery {
  delivery_id: string;
  root_id?: string;
  reply_to?: string;
  topic_id: string;
  /** "user" 或发件成员 instance_id。 */
  sender: string;
  sender_label?: string;
  target_instance: string;
  target_label?: string;
  target_sid?: string;
  hop: number;
  /** delivered（有证据）/ stalled（待核实，不自动重发）/ failed（确定没发）/
   *  queued（排队中）/ stopped（已停止 / 撤销）。 */
  state: "delivered" | "stalled" | "failed" | "queued" | "stopped" | "pending";
  evidence_id?: string;
  reason?: string;
  generation: number;
  created?: number;
  late_result?: string | null;
  /** 显式重试的关联（P09-03）：本条重试自哪条 failed；旧条目被哪条接手。 */
  retry_of?: string;
  retried_by?: string;
}

/** 话题（团队下的一条公共消息流）。旧群只有隐式默认话题 main。 */
export interface TeamTopic {
  topic_id: string;
  title: string;
  main_session_id: string;
  state: TeamTopicState;
  paused_reason?: string;
  /** 每次 stop / resume 递增；停止后的迟到结果按它判旧。 */
  generation: number;
  budget: { max_responses: number; max_hop: number; used: number };
  /** 成员在本话题的专属工作会话（按需创建；空上下文）。 */
  member_sessions?: Record<string, { active_sid: string; sids: string[] }>;
  /** 新话题的独立工作目录（默认空）；挂载只认 mounts 里明确写给该成员的条目。 */
  workspace?: string;
  mounts?: Array<{ folder: string; instance_ids: string[] }>;
  implicit?: boolean;
  deliveries?: TopicDelivery[];
  created?: number;
}

export interface Team {
  id: string;
  name: string;
  project_slug: string;
  main_session_id: string;
  leader_instance_id?: string;
  /** v1.3：交流模式与主持人（允许没有负责人）。 */
  mode?: TeamMode;
  moderator_instance_id?: string;
  topics?: TeamTopic[];
  /** 已移出成员的署名墓碑（历史消息仍可解析原身份；ID 不复用）。 */
  departed?: Array<{ instance_id: string; agent_id: string; display_name: string; left_at?: number }>;
  members: Array<{
    instance_id: string;
    agent_id: string;
    display_name: string;
    session_id: string;
    role: "leader" | "member";
    status: TeamMemberStatus;
    status_detail: string;
    machine?: string;
    last_active?: number;
    created?: number;
    duty?: string;
    restrict_tools?: string[];
    deny_tools?: string[];
  }>;
  shared_workspace?: {
    workspace?: string;
    context_folders?: string[];
    primary_folder?: string | null;
  };
  created?: number;
  updated?: number;
  /** 归档（P2）：收起不删——主会话/成员/会话全保留，取消归档即恢复。 */
  archived?: boolean;
  /** 领队 persona（主会话的 agent id）：成员面板置顶展示「领队 · 主会话」。 */
  main_agent_id?: string;
  /** 团队共享记忆 TEAM.md 非空（§5.4）——「👥 TEAM.md」chip / 编辑入口判据。 */
  has_team_md?: boolean;
  /** 前端渲染用：成员行（含实时状态）+ 上卷摘要。 */
  member_rows?: TeamMemberRow[];
  rollup?: TeamRollup;
}

/** @投递的三态回执（§5.3.3）。stalled 时不要自动重发——先看成员工作台。 */
export interface DeliverReceipt {
  ok: boolean;
  receipt: "delivered" | "stalled" | "failed";
  reason?: string;
  /** v1.3：同动作键重放（返回原回执，未再投递）。 */
  replay?: boolean;
  delivery_id?: string;
  topic_id?: string;
  target_label?: string;
  instance_id?: string;
  session_id?: string;
  steer_id?: string;
  channel?: "steer" | "turn" | "queue";
  error?: string;
}

/** 回帖标记（messages_ui 序列化出的 teamReply，§5.2 要点 2）。 */
export interface TeamReplyMeta {
  team_id: string;
  instance_id: string;
  member_session_id: string;
  display_name: string;
  truncated: boolean;
  /** v1.3：署名标签（昵称 ·短ID）、所属话题、回复的投递、转交深度。 */
  instance_label?: string;
  topic_id?: string;
  delivery_id?: string;
  reply_to?: string;
  hop?: number;
  /** 停止后的迟到回帖：只落记录，公共流里是一条停止标记。 */
  stopped?: boolean;
}
