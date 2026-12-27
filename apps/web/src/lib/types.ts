export type Priority = "high" | "medium" | "low";

// Long-running per-session goal (goal-design.md). One goal per session.
export type GoalStatus = "active" | "paused" | "blocked" | "usage_limited" | "complete";

export interface Goal {
  goal_id: string;
  objective: string;
  status: GoalStatus;
  blocked_reason?: string;
  time_used_seconds: number;
  turns_used: number;
  agent_id?: string | null;
  created_at: number;
  updated_at: number;
}

export interface Todo {
  id: string;
  title: string;
  priority: Priority;
  category: string;
  due: string;
  done: boolean;
  emoji?: string; // optional icon rendered before the title
  tags?: string[]; // free-form labels
  session_ids?: string[]; // sessions where the item was mentioned/worked on
  artifact_ids?: string[]; // deliverables linked to the item
  links: { session_id?: string; workflow_id?: string };
  // Loose external refs — one entry per attached TODO platform. Unknown keys
  // preserved; see runtime todo-providers for the provider registry.
  ext?: TodoExtRef[];
  created: number;
  completed_at: number | null;
}

export interface TodoExtRef {
  provider?: string;
  id?: string;
  url?: string;
  title?: string;
  due?: string;
  [k: string]: unknown;
}

export interface TodoProvider {
  id: string;
  label: string;
  skill?: string | null;
  mcp?: string | null;
  auto_push?: boolean;
  source?: string;
}

export interface TodoSyncEntry {
  todo_id: string;
  provider: string;
  ext_id: string;
  direction: string;
  run_id: string;
  status: "running" | "ok" | "failed" | string;
  error?: string;
  at: number;
}

export interface AgentConfig {
  id: string;
  name: string;
  icon: string;
  color: string;
  system_prompt: string;
  provider: string;
  model: string;
  /** Mirrors runtime provider_is_deliberate: the provider was deliberately
   * chosen for this agent (saved via Agents settings), not the seed value. */
  provider_explicit?: boolean;
  /** Per-type sub-agent model overrides (model-assignment-design.md §2.1):
   *  key = subagent type name; absent = inherit (type frontmatter → parent
   *  session model). Saved via the Agents page's Sub-agent models section. */
  subagent_models?: Record<string, { provider: string; model: string }>;
  /** 默认思考档位（thinking-effort-design §9 P1）：新建会话未显式选档时的
   *  兜底；""/缺省 = auto。只影响会话创建，不改已建会话。 */
  thinking_effort?: string;
  tools_allow: string[];
  /** Connector ids this agent may NOT use (connector-module-design §8).
   *  Denylist: [] = all enabled connectors; per-agent can only restrict. */
  connectors_deny?: string[];
  memory_scope: string;
  /** 职责 / 简介（agent-product-review v1.3 P04）：目录、详情头与首页展示，
   *  不进模型提示。 */
  description?: string;
  /** 归档时间（ISO）；非空 = 只读、暂停新调用、可恢复。 */
  archived_at?: string | null;
  /** 乐观并发版本（P04-06）：PUT 带 expected_revision，不匹配即 409。 */
  revision?: number;
  /** 服务端派生（非配置字段）：默认人与排序解耦（P04-02）。 */
  is_default?: boolean;
  archived?: boolean;
  /** 本能策略（agent-product-review §8.1 P12）：learn=采样/分析；apply=注入。
   *  缺省全开；目录在 agents/<id>/instincts/，复制不带样本。 */
  instinct_policy?: { learn: boolean; apply: boolean };
  status: string;
}

export type ReasoningMode = "standard" | "persistent";
export type ServiceTier = "follow" | "default" | "priority" | "ultrafast";

export type ThinkingEffort = "auto" | "off" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra";

export type CodexMaxEffort = Extract<ThinkingEffort, "xhigh" | "max" | "ultra">;
export type ModelTagRecommendation = { tag: "codex"; max_effort?: CodexMaxEffort };
export type ModelTag = ModelTagRecommendation & {
  ultrafast?: boolean;
  anthropic_effort_field?: "output_config" | "reasoning_effort";
};

export interface ProviderConfig {
  model_tags?: Record<string, ModelTag>;
  /** Model-specific options advertised by the runtime, excluding auto. */
  model_thinking_efforts?: Record<string, Exclude<ThinkingEffort, "auto">[]>;
  model_reasoning_modes?: Record<string, ReasoningMode[]>;
  model_service_tiers?: Record<string, ServiceTier[]>;
  enabled: boolean;
  protocol: "anthropic" | "openai" | "openai-compatible" | string;
  api_key: string;
  base_url: string;
  default_model?: string;
  model?: string;
  name?: string;
  /** The provider's model list (``models[]`` on the wire). The chat's model
   *  picker enumerates THIS — one row per entry — since a session can be pinned
   *  to any of them; ``default_model`` is only the pre-selected one.
   *
   *  Missing from this type until now, which is why the picker was written
   *  provider-by-provider against ``default_model`` alone and every extra model
   *  was unreachable from chat. */
  models?: string[];
  max_tokens?: number;
  temperature?: number;
  timeout_s?: number;
  org_id?: string;
  // Anthropic-compatible gateways that expect `Authorization: Bearer` instead of x-api-key.
  bearer_auth?: boolean;
  // Anthropic protocol only: bind the provider-side `web_search` server tool so
  // the gateway runs the search, instead of Ginno scraping a public engine.
  server_web_search?: boolean;
  server_web_search_max_uses?: number;
  // Ask OpenAI-compatible gateways (e.g. Qwen / DashScope) to use the model's
  // built-in web search (request body `enable_search: true`).
  enable_search?: boolean;
  // Hybrid-thinking models (Qwen3 commercial line etc.) default to thinking
  // OFF server-side; opt in via request body `enable_thinking: true` so the
  // endpoint streams `reasoning_content` deltas (rendered as thinking blocks).
  enable_thinking?: boolean;
  // 思考档位能力声明（thinking-effort-design §7）：auto = 按协议 + 模型名
  // 启发式；none = 显式不支持（chip 菜单置灰 + 服务端把档位按 auto 处理）。
  thinking_mode?: "auto" | "budget" | "effort" | "none";
  // 档位 → token 预算覆盖（anthropic / qwen 方言用）；缺省用内置 4k/16k/32k。
  thinking_budgets?: { low?: number; medium?: number; high?: number };
  /** 思考参数风格覆写（2026-11-04）：Qwen 套 Anthropic 壳的网关（如 Magpie
   *  TestChannel）只吃 reasoning_effort 且服务端自动注入，任何 thinking 参数
   *  都 400。"reasoning_effort" 直传档位；缺省 auto = 按协议发 thinking。 */
  thinking_param_style?: "auto" | "reasoning_effort";
  /** 网关私有参数透传（如 enable_thinking），原样并进请求 body。 */
  extra_body?: Record<string, unknown>;
}

export type Providers = Record<string, ProviderConfig>;

// ---- multi-provider model configs (multi-provider-model-config.md §3.1) ----
// New array-shaped settings key `model_configs`; protocol enum is kebab-case.
// The three built-in legacy ids (anthropic/openai/custom) survive as ordinary
// config ids so existing agent/session/usage references stay valid.
export type ModelProtocol = "anthropic" | "openai-compatible" | "openai-responses";

export interface ModelConfig {
  id: string; // stable key ("anthropic"/"openai"/"custom" for migrated slots, "prov_*" for new)
  name: string; // user-readable, required
  protocol: ModelProtocol;
  kind?: "chat" | "asr"; // chat (default) drives turns; asr = speech-to-text card (ginno_runtime.asr), never a chat default
  base_url: string;
  api_key: string;
  org_id?: string; // openai-responses only
  enable_image_generation?: boolean; // OpenAI Responses chat connections
  image_generation_model?: string; // ID at the same gateway's Images API
  bearer_auth?: boolean; // anthropic only: Authorization: Bearer instead of x-api-key
  server_web_search?: boolean; // anthropic only: gateway-side web_search tool
  server_web_search_max_uses?: number;
  models: string[]; // replaces the old single model/default_model field
  default_model: string; // must be a member of models
  model_tags?: Record<string, ModelTag>;
  max_tokens: number;
  context_window?: number; // model context window (tokens); 0/absent = unknown
  temperature: number;
  timeout_s: number;
  enable_search?: boolean; // openai-compatible private body param (Qwen/DashScope…)
  enable_thinking?: boolean; // openai-compatible hybrid-thinking opt-in
  thinking_mode?: "auto" | "budget" | "effort" | "none"; // 思考档位能力声明（设计 §7）
  thinking_budgets?: { low?: number; medium?: number; high?: number }; // 档位预算覆盖
  /** 思考参数风格覆写（2026-11-04）：{"reasoning_effort"} = 直传档位、不发
   *  thinking 块参数（Qwen-on-Anthropic 网关如 Magpie TestChannel 必需——其
   *  服务端自动注入 reasoning_effort，任何 thinking 参数都 400）。 */
  thinking_param_style?: "auto" | "reasoning_effort";
  /** 网关私有参数透传（如 enable_thinking），原样并进请求 body。 */
  extra_body?: Record<string, unknown>;
  enabled: boolean;
  // Unix seconds of the last successful verify (persisted server-side);
  // null/absent = never verified. last_error holds the most recent failure.
  verified_at?: number | null;
  last_error?: string | null;
}

// Refusal detail returned by PUT/verify when the target config is the global
// default or still referenced (Q8). Values are counts or id lists depending
// on the backend — render defensively (see describeRefs).
/** 删除守卫的拒绝结构:PUT /api/model_configs 被拦(400)时的 `references`,
 * 按配置 id 分组的引用清单(agent 带 id 和 name)+ 是否为当前默认。
 * 与 DELETE /api/model_configs/{id} 的 references 同形。
 * `subagents` 只在「agent 的 provider 不指向它、但某个子代理类型绑定了它」
 * 时出现——那种引用在 agent 的 provider 下拉里看不见,必须点名。 */
export interface ModelConfigReference {
  agents?: { id: string; name?: string; subagents?: string[] }[];
  is_default?: boolean;
}

export type MemoryMode = "native" | "hindsight" | "off";

export interface SessionMeta {
  memory_mode?: MemoryMode;
  id: string;
  title: string;
  title_auto?: boolean;
  icon: string;
  agent_id: string | null;
  provider: string;
  model: string;
  /** 思考档位（thinking-effort-design §2）："auto"（缺省，跟随 provider 配置）
   *  或显式档位。运行中换档 = PATCH 热切（下一 superstep 生效）。 */
  thinking_effort?: ThinkingEffort;
  reasoning_mode?: ReasoningMode;
  service_tier?: ServiceTier;
  created: number;
  updated: number;
  /** Latest execution and terminal timestamps (seconds since the epoch). */
  last_run_at?: number;
  last_finished?: number;
  last_error?: { at?: number; turn_id?: string; message?: string } | null;
  // Context folder mounts (docs/context-folders-design.md): library ids +
  // the one mount whose dir is the bash cwd / relative-path base.
  context_folders?: string[];
  primary_folder?: string | null;
  project_slug?: string;
  skill_dirs?: string[];
  session_mcp?: unknown[];
  env_passthrough_keys?: string[];
  restrict_tools?: string[];
  tool_policy?: object;
  // Bound workflow for workflow-dev refine sessions (injected every turn).
  workflow_id?: string | null;
  // 侧栏置顶（sidebar pin）：显式置顶的会话排在天分组之上。
  pinned?: boolean;
  /** 会话归档状态。新回合开始时由服务端恢复。 */
  archived?: boolean;
  archived_auto?: boolean;
  // "quick" = created by the floating quick-chat window
  // (docs/floating-window-design.md §1.1); regular sessions omit the field.
  // "subagent" = a spawned child session (subagent-design.md §4.1); the parent
  // linkage lives in parent_session_id/depth/subagent below.
  // "scheduled" = 定时任务影子会话（scheduled-tasks-design.md §4.3）；列表与
  // 搜索均整类隐藏（§10 决议 5），只能从 /scheduled 的执行记录/时间条进入回放。
  type?: "quick" | "subagent" | "scheduled" | "delegation" | "team" | "team-member" | "channel" | "main";
  /** Worker 协议「接活」标注（worker-protocol-design §2，扇形菜单入口）：
   *  main 会话是否接受跨会话派活。缺省 = 接活（main 本身也是 worker）；
   *  false = 用户显式关闭（不出现在 worker 花名册、assign 被拒）。
   *  只对 main 生效，task-typed 天生 worker。 */
  worker?: boolean;
  /** type="channel" 专用：来源渠道（"wecom" | "dingtalk"）。桌面端只读视图——
   *  对话在 IM 侧进行，agent/模型/挂载目录仍可在桌面改（下一条消息生效）。 */
  channel?: string;
  /** delegation 专用：running | success | error | timeout（bg 终态/启动对账写入） */
  stop_reason?: string;
  /** Session label/icon（session-label-icon-design.md §1）：用户手打的视觉
   *  分类——icon ∈ 8 受控枚举（null = 未设置），labels ≤3 个（[] = 未设置）。
   *  注意：这与 agent 图标的 meta.icon 无关（后端存 tag_icon，透出为 label_icon）。 */
  label_icon?: string | null;
  labels?: string[];
  backend?: string;
  mode?: string;
  /** 远端会话（remote-session-design.md R1）：归属的 A2A peer slug。
   *  挂上后每轮 turn 在远端节点执行；缺省/null = 本地。后端落盘并在
   *  重启后恢复，前端只读（定案 #11：不支持中途切换执行方）。 */
  remote_peer?: string | null;
  /** 远端执行方**显示名**（后端 PeerStore 就地解析、随 session 载荷下发；
   *  找不到时后端回 slug）。前端模型 chip/远端徽标优先用它，避免各自
   *  useA2aPeers 异步拉取落定前 {name} 占位符闪 slug（i18n 错位竞态）。 */
  remote_peer_name?: string | null;
  /** 跨设备同步：另一台设备上会话的只读副本（执行权在对方）。判定见 remoteGuard.isSyncReadonly。 */
  sync_readonly?: boolean | null;
  /** 交接后的持有方；只读镜像没有这一项。 */
  sync_readonly_holder?: string | null;
  /** 个人会话身份只读原因（agent 方案 v1.3 P03）：没有身份的升级前旧会话
   *  （SESSION_AGENT_UNBOUND）或绑定的角色已被删除（SESSION_AGENT_UNAVAILABLE）。
   *  由运行时随会话载荷派生，与回合守卫同一判定；可续聊时缺省。 */
  agent_readonly?: "SESSION_AGENT_UNBOUND" | "SESSION_AGENT_UNAVAILABLE" | null;
  // 影子会话所属的执行记录 run_id（§4.3）；普通会话缺省。
  schedule_run_id?: string;
  // ---- subagent (subagent-design.md §4.1；与共享契约 1 同形) ----
  // Parent session (main conversation or an upper-layer subagent).
  parent_session_id?: string;
  // 0/1/2 — main conversations and plain sessions omit the field.
  depth?: number;
  subagent?: SubagentMeta;
  // 服务端会话未读（runtime session_unread 收件箱语义，list_sessions 装饰）：
  // 侧栏紫点的单一事实源，跨重启保留；前端内存 map 只是 message.end 瞬时
  // 的乐观覆盖层。
  unread?: boolean;
}

export type SubagentStatus = "running" | "waiting" | "done" | "failed" | "stopped";

export interface DeliveredFile {
  path: string;
  size: number;
  sha256: string;
  ref: string;
  file_id: string;
  artifact_id: string;
}

export interface FileDelivery {
  attempt_id: string;
  manifest_path: string;
  files: DeliveredFile[];
}

export interface ExchangeFields {
  input_files?: string[];
  expected_outputs?: { path: string; required?: boolean }[] | null;
  delivery?: FileDelivery;
}

export interface SubagentMeta extends ExchangeFields {
  exchange_id?: string;
  exchange_plan_id?: string;
  error?: string;
  goal: string;
  constraints: string;
  acceptance: string;
  origin: "user" | "agent";
  status: SubagentStatus;
  result_summary: string;
  // P3 共享契约 2：spawn 模式。"standard" = 全新上下文（默认）；"fork" = 初始
  // 历史为父对话 checkpoint 副本。P1/P2 存量无此字段，视为 "standard"。
  mode?: "standard" | "fork";
  // P3 契约 1：命中的子代理类型名（Ginno 子代理必填）。UI 用它替代继承来的
  // persona 名（子会话的 persona 永远是父会话那个，标注没有信息量）。
  agent_type?: string;
}

// WS 帧 subagent.spawned（契约 2）——广播到父 session 与子 session 的所有 socket。
export interface SubagentSpawnEvent extends Partial<Pick<SessionMeta,
  "provider" | "model" | "thinking_effort" | "service_tier" | "remote_peer" | "remote_peer_name"
>> {
  session_id: string;
  parent_session_id: string;
  goal: string;
  constraints?: string;
  acceptance?: string;
  depth?: number;
  origin?: "user" | "agent";
  title?: string;
  /** 命中的子代理类型名（~/.ginno/agents/subagents/*.md），Ginno 子代理必填 */
  agent_type?: string;
  /** 会话类型透传:"delegation" = 委托子会话(store 按 delegation 行渲染,不加发起卡) */
  type?: string;
  /** delegation 专用:外部后端名(claude/pi/codex/dsh) */
  backend?: string;
  /** 占位行图标(delegation 传 terminal;缺省 boxes) */
  icon?: string;
}

// WS 帧 subagent.status（契约 2）。
export interface SubagentStatusEvent {
  delivery?: FileDelivery;
  session_id: string;
  parent_session_id: string;
  status: SubagentStatus;
  result_summary?: string;
  error?: string;
}

// ---- 拆分方案（P2 共享契约 1/2，subagent-design.md §5.1/§5.2）----------------
// WS 下行 subagent.plan：LLM 拆分结果，广播到当前 session 的 socket。用户在
// 拆分方案卡片里确认/编辑后才批量 spawn（防泛滥闸门，设计 §5.2）。
export interface SubagentPlanSubtask {
  agent_type: string;
  goal: string;
  constraints?: string;
  acceptance?: string;
  // 委派理由（附录 A.7）：用户快速判断拆分是否合理的主要审阅物。
  reason?: string;
}

export interface SubagentPlanEvent {
  plan_id: string;
  session_id: string;
  task: string;
  subtasks: SubagentPlanSubtask[];
  agent_types?: { name: string; description?: string }[];
}

// WS 下行 subagent.plan.cancelled（P3 共享契约 5）：另一个窗口（或 runtime 侧
// 主动）取消了一个还在 pending 的拆分方案——本窗口把对应卡片翻成已取消态。
export interface SubagentPlanCancelledEvent {
  plan_id: string;
  session_id?: string;
}

// A registered context folder (~/.ginno/folders.json entry).
export interface FolderEntry {
  id: string;
  path: string;
  name: string;
  access: "ro" | "rw";
  load_rules: boolean;
  /** 新建会话自动挂载(home-mount-picker-design.md §2.2)——首页 pending 预填来源 */
  auto_mount?: boolean;
  /** 运行时数据 home 内路径：强制只读（特权挂载，库层钳制） */
  forced_ro?: boolean;
  added?: string;
  last_used?: string;
}

// Resolved mount as seen by a session (context_dirs entry).
export interface ContextDirEntry {
  id: string;
  path?: string;
  name?: string;
  access?: "ro" | "rw";
  load_rules?: boolean;
  missing?: boolean;
}

export interface FolderProbe {
  ok: boolean;
  error?: string;
  path?: string;
  is_dir?: boolean;
  /** 路径位于运行时数据 home 内 → 挂载前必须过特权确认弹层 */
  runtime_home?: boolean;
  file_count?: number;
  file_count_truncated?: boolean;
  has_git?: boolean;
  rule_file?: string | null;
  already_registered?: boolean;
}

export interface VerifyResult {
  ok: boolean;
  error?: string;
  latency_ms?: number;
}

// Cumulative model usage for one session, pushed by the runtime `usage` WS
// event (docs/design/world-state-plan.md D2/D4). Tokens are provider-reported;
// cache_read is the prompt-cache hit portion billed at cache rates.
export interface SessionUsage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  /** 思考 token（thinking-effort-design §8）：output 的子集，尽力提取
   *  （OpenAI 系 completion_tokens_details / anthropic thinking）；老记录缺省。 */
  reasoning_tokens?: number;
  calls: number;
}

// Context-window occupancy for the TopBar ring: the WHOLE prompt of the most
// recent LLM call (runtime usage.context_state — input already includes cache
// read/creation) against the session model's resolved window. This is a
// *current state*, replaced (not accumulated) on every turn.
// threshold/compact_pct（2026-11-16 预警口径统一）：自动压缩触发点与
// 占用÷阈值——大窗口模型上 threshold 只占窗口 50%，按窗口百分比分档的
// 预警永远晚于压缩触发；圆环变色优先按 compact_pct，缺省回退旧 percent。
export interface ContextState {
  tokens: number;
  window: number;
  percent: number;
  threshold?: number;
  compact_pct?: number;
}

// One WorldState change announced via the `context.updated` WS event (C3).
export interface ContextChange {
  section: string; // environment | permissions | agent | skills | memory | mcp
  summary: string;
}

export interface WorkflowStep {
  id: string;
  title: string;
  status: string;
  output?: string;
  agent_id?: string | null;
  /** Replayed from the cross-run result cache — no model call (odw-comparison P1-①). */
  cached?: boolean;
}

export interface WorkflowDef {
  id: string;
  name: string;
  description: string;
  steps: WorkflowStep[];
  version?: number; // current DSL version (P1+)
  dsl?: Record<string, unknown>; // compiled DSL (P1+); absent on legacy payloads
  system?: boolean; // built-in seed: listed but not deletable
}

export interface WorkflowRun {
  id: string;
  workflow_id: string;
  name: string;
  status: string;
  steps: WorkflowStep[];
  started: number;
  updated: number;
  dsl_version?: number; // DSL version this run executed (P2+)
  error?: string | null; // last failure reason (failed/interrupted/cancelled)
  // Structured companion of `error` for localization: which node failed + the
  // trimmed traceback. Optional on legacy runs (created before this existed).
  error_detail?: { node_id?: string | null; traceback?: string | null } | null;
  finished?: number | null; // wall-clock end for terminal runs
  // Count of soft-failed steps (on_error="continue", stability plan P2): the
  // run still ends "done" but with degraded output — UI shows a ⚠ badge.
  warnings?: number;
  context_override?: Record<string, unknown> | null; // inputs this run executed with
  retried_from?: string | null; // run id this one re-executes
  retry_run_id?: string | null; // set on the original once it has been retried
  session_id?: string | null;
  present_in_session_id?: string | null;
  // 触发来源（scheduled-tasks-design §5.3）：调度器创建的 run 打
  // "schedule"，Workflows 运行列表据此显示「⏰ 定时」徽标；手动/会话内运行缺省。
  origin?: string | null;
  // Why the run is paused (workflow-ux-redesign P1): stamped by the server when
  // the run transitions to "paused". kind "human" → show the question card;
  // "manual" → user pause (#14), generic 继续/取消 controls.
  pending_interrupt?: {
    kind?: string; // "human" | "manual" | "supervisor"
    node_id?: string | null;
    question?: string | null;
    // Present when auto-mode escalation parked the run at a supervisor gate
    // (design B P2.5): why the adjudicator handed off to a human, plus what it
    // would have done on its own.
    fallback_reason?: string; // "low-confidence" | "interventions-exceeded" | "token-budget" | "retry-limit" | "judge-error"
    auto_suggestion?: string | { decision?: string; confidence?: number; reason?: string } | null;
    [k: string]: unknown;
  } | null;
}

/** One execution event from ``runs/<id>.events.jsonl`` (GET /workflow_runs/{id}/events).
 *  Kept open-ended ([k: string]: unknown) so existing `Record<string, unknown>`
 *  consumers keep compiling while new fields ride along. */
export interface WorkflowRunEvent {
  ts?: number;
  run_id?: string;
  seq?: number; // monotonic per run (design B P2): WS dedup after a reconnect
  kind?: string; // node_enter | node_exit | tool_call | tool_result | context_write | loop_iter | loop_skip | loop_cap | interrupt | resume | error | done | paused | cancelled | interrupted
  node_id?: string | null;
  node_type?: string;
  status?: string;
  error?: string;
  traceback?: string; // present on error events (trimmed tail)
  name?: string; // tool_result: tool name
  content?: string; // tool_result: output (server caps at 2000 chars)
  calls?: Array<{ name?: string; args?: unknown }>; // tool_call
  keys?: string[]; // context_write
  method?: string; // context_write: "write_json" | "llm" (master-plan §2.2)
  usage?: { input_tokens?: number; output_tokens?: number }; // node_exit telemetry
  index?: number; // loop_iter
  of?: number; // loop_iter
  question?: string; // interrupt
  [k: string]: unknown;
}

export interface Artifact {
  id: string;
  kind: string;
  name: string;
  ref: string;
  session_id?: string | null;
  created: number;
  schema?: string; // user-corrected schema summary (prompt-injection override)
  // 来源会话标题（纯展示——跨会话条目在 @ 菜单里标注出处）
  session_title?: string;
  // "remote"：远端会话 attach_ref 落地条目——ref 是对端机器上的路径，
  // 本机按设计不存在；点击降级为远端提示（不静默失败）。
  origin?: string;
}

// Metadata inspector payload for one artifact (GET /api/artifacts/{id}/metadata).
export interface ArtifactMeta {
  ok: boolean;
  error?: string;
  artifact?: Artifact;
  file?: FileEntry | null;
  exists?: boolean;
  schema?: string;
  schema_source?: "override" | "computed" | "";
  relink_candidates?: string[];
}

// Inspector edits (PUT /api/artifacts/{id}). schema = injection override;
// file_kind = registry classification correction.
export interface ArtifactPatch {
  name?: string;
  kind?: string;
  schema?: string;
  file_kind?: string;
  relink?: { path: string; expected_ref: string; expected_file_id: string | null };
}

// ---- files (upload / preview) ----
// Summary row returned by GET /api/skills — feeds the composer's / command menu.
export interface SkillInstallScript {
  id: string;
  kind: "file" | "package_script" | "skill_md" | string;
  path: string;
  line?: number;
  script?: string;
  detail?: string;
}

export interface SkillScanFinding {
  severity: "high" | "medium" | "low";
  category: string;
  file: string;
  line?: number | null;
  detail?: string;
}

export interface SkillIntegrity {
  status: "ok" | "pending" | "changed" | "unrecorded" | "builtin" | "external" | string;
  digest?: string;
  recorded_digest?: string;
  source?: {
    kind?: string;
    path?: string | null;
    repo_root?: string;
    remote?: string;
  } | null;
  scan?: {
    grade: "high" | "medium" | "low" | "none" | string;
    findings: SkillScanFinding[];
    scanned_files?: number;
  } | null;
  install_scripts?: SkillInstallScript[];
  approved_scripts?: string[];
  installed_at?: string | null;
  confirmed_at?: string | null;
}

export interface SkillImportedRow {
  name: string;
  description: string;
  from: string;
  scope?: string;
  source?: SkillIntegrity["source"];
  scan?: SkillIntegrity["scan"];
  install_scripts?: SkillInstallScript[];
  approved_scripts?: string[];
  requires_confirmation?: boolean;
  integrity?: { status: string };
}

export interface SkillSummary {
  name: string;
  description: string;
  trigger: string; // user-invocable | model-invocable | both
  tools: string[];
  builtin?: boolean; // shipped with Ginno; cannot be deleted
  scope?: string;
  source_kind?: string; // local | repo | third_party | builtin
  requires_confirmation?: boolean;
  integrity?: SkillIntegrity;
}

export interface FileEntry {
  id: string;
  name: string;
  path: string;
  kind: string; // spreadsheet | table | document | presentation | pdf | data | text | image
  mime?: string;
  size?: number;
  session_id?: string;
  artifact_id?: string | null;
  stale?: boolean;
  mtime?: number;
}

// Settings → 会话文件: one row per per-session files directory.
export interface SessionDirSummary {
  project_slug: string;
  session_id: string;
  title?: string | null; // null → session deleted (dir preserved, orphaned)
  orphaned: boolean;
  dir: string;
  file_count: number;
  total_bytes: number;
  mtime: number;
}

export interface SessionDirEntry {
  name: string;
  type: "file" | "dir";
  size: number;
  mtime: number;
}

export interface FilePreviewSheet {
  name: string;
  rows: number;
  cols: number;
}

export interface FilePreviewColumn {
  name: string;
  dtype: string;
}

// Tables → paginated grid; documents → markdown. Discriminated by `kind`.
export interface ZipPreviewEntry {
  path: string;
  directory: boolean;
  size: number;
}

export interface FilePreview {
  ok: boolean;
  error?: string;
  file?: FileEntry;
  kind: string;
  // table kinds:
  sheets?: FilePreviewSheet[];
  sheet?: string;
  columns?: FilePreviewColumn[];
  rows?: string[][];
  total_rows?: number;
  offset?: number;
  limit?: number;
  zip_entries?: ZipPreviewEntry[];
  zip_omitted?: number;
  // document kinds:
  markdown?: string;
  metadata?: Record<string, unknown>;
}

// ---- knowledge base / LLMWiki ----
export interface WikiSearchResult {
  excerpt?: string;
  title: string;
  path: string;
  tags: string[];
  summary: string;
  score: number;
  matched_terms: string[];
}

export interface WikiPage {
  title: string;
  path: string;
  tags: string[];
  links: string[];
  modified: number;
  type?: string | null;
  confidence?: string | null;
}


// 以下类型域已按域拆分到 ./types/*，此处统一再导出，调用方 `@/lib/types` 零改动。
export * from "./types/memoryWiki";
export * from "./types/usage";
export * from "./types/schedule";
export * from "./types/team";
