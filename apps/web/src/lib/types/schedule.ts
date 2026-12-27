// ---- 定时任务（docs/scheduled-tasks-design.md §4；字段名是跨 agent 契约）----
export type ScheduleTargetType = "prompt" | "workflow";

/** prompt 目标：每次触发新建影子会话跑一轮（§4.1）。 */
export interface ScheduleTargetPrompt {
  type: "prompt";
  prompt: string;
  agent_id?: string | null;
  project_slug?: string | null;
}

/** workflow 目标：headless run，输入落 context_override（§4.1）。 */
export interface ScheduleTargetWorkflow {
  type: "workflow";
  workflow_id: string;
  /** Missing or null follows the latest published workflow. */
  workflow_version?: number | null;
  context_override?: Record<string, unknown> | null;
}

export type ScheduleTarget = ScheduleTargetPrompt | ScheduleTargetWorkflow;

/** 四种预置计划（§4.1）。weekly 多选：weekdays 0=周日（新契约，非空数组）；
 * 旧单值 weekday 仍在读侧兼容（无数据迁移，新写一律 weekdays）。
 * once.at 为本地时间字符串。 */
export type SchedulePlan =
  | { kind: "interval"; minutes: number }
  | { kind: "daily"; at: string }
  | { kind: "weekly"; weekdays?: number[]; weekday?: number; at: string }
  | { kind: "once"; at: string };

/** 冗余展示字段：最近一次执行的摘要（§4.1 last_run）。trigger 是该次执行
 *  的触发来源（schedule/manual/catch_up）——判断「按计划 vs 手动」用；
 *  老数据无此字段（undefined），按未知处理。 */
export interface ScheduleLastRun {
  run_id: string;
  status: string;
  started?: number | null;
  finished?: number | null;
  trigger?: string;
}

export interface ScheduleTask {
  id: string;
  name: string;
  target: ScheduleTarget;
  schedule: SchedulePlan;
  enabled: boolean;
  notify?: boolean; // P1
  /** 任务级模型覆盖（仅 prompt 目标生效）；null/缺省 = 跟随 agent/全局默认。 */
  model?: { provider: string; model: string } | null;
  /** 任务级思考档位覆盖（thinking-effort-design §9 P1）：拉起的影子会话用
   *  该档位创建；"auto"/缺省 = agent 默认链。 */
  thinking_effort?: "auto" | "off" | "low" | "medium" | "high";
  created: number;
  updated: number;
  /** 调度器回写（epoch 秒）；UI 冷启动即有值。null/缺省 = 暂停或单次已完成。 */
  next_run_at?: number | null;
  last_run?: ScheduleLastRun | null;
  /** P0-1：最近一次成功（失败不会覆盖它），任务卡展示「上次成功」。 */
  last_success?: { run_id: string; finished: number } | null;
  /** 按计划生命周期的最近结果（schedule-integrity）：只记 schedule/catch_up
   *  触发（manual 立即执行不写）与 missed/caught_up 记账——「成功/失败/跳过/
   *  错过」是与 enabled 开关独立的执行事实。once 任务的生命周期结论（完成/
   *  错过/按计划失败）只读这里。undefined = 无元数据的老任务（前端按
   *  last_run 回退兼容）；null = 新任务尚无按计划事件。 */
  last_scheduled?: ScheduleLastRun | null;
}

/** 未读执行结果统计（schedule-unseen）：侧栏红点 + 执行记录页签角标。 */
export interface ScheduleUnseen {
  /** 全部终态未读（ok/error/missed/skipped_overlap；running 不算结果） */
  total: number;
  error: number;
  missed: number;
  /** 执行中 run 数（2026-11-19 侧栏彩虹点；runtime unseen_summary 顺带产出） */
  running?: number;
}

/** GET /api/schedule → 全局配置 + 任务列表。keep_awake 是唯一真值（§3.3）。 */
export interface ScheduleConfig {
  enabled: boolean;
  keep_awake: boolean;
  tasks: ScheduleTask[];
  /** 后端未见该字段时按 0 处理（旧 runtime 降级） */
  unseen?: ScheduleUnseen;
  /** 调度租约状态（scheduler-standby 防呆）：standby = 本实例抢不到
   *  flock，正常是另一实例在跑；异常是残留进程持锁不走 tick，本应用
   *  定时任务全部静默不执行。holder_pid 是锁文件里持锁方写的 pid；旧
   *  runtime 无整个字段（undefined 降级不显示横幅）。 */
  scheduler?: {
    lease: "active" | "standby";
    standby_since: number | null;
    holder_pid: number | null;
  };
}

/** 执行记录行（§4.2 jsonl，同 run_id 末行胜出；API 已去重）。 */
export interface ScheduleRun {
  run_id: string;
  task_id: string;
  task_name: string;
  target_type: ScheduleTargetType;
  trigger: "schedule" | "manual" | "catch_up" | string;
  status:
    | "running"
    | "ok"
    | "error"
    | "skipped_overlap"
    | "missed"
    | "caught_up"
    | string;
  scheduled_at: number | null;
  started_at: number | null;
  finished_at: number | null;
  /** prompt 目标：影子会话 id；workflow 目标：null。 */
  session_id: string | null;
  /** workflow 目标；prompt 为 null。 */
  workflow_id: string | null;
  workflow_run_id: string | null;
  summary: string | null;
  error: string | null;
  /** P0-1 失败归类（runtime_stale/auth/rate_limit/content_policy/stall/
   *  interrupted/network/unknown）+ 人话提示，UI 直接展示。 */
  error_kind?: string | null;
  error_hint?: string | null;
  /** 会话被删除后引用被清空（DATA-06）：记录保留，但不能再跳转。 */
  session_missing?: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  /** 已读标记（GET /api/schedule/runs 每行附带；缺省视为已读，不画红点） */
  seen?: boolean;
  /** 最近一次 fork 出的普通会话（schedule-followup；「打开上次会话」用） */
  forked_session_id?: string | null;
}

/** GET /api/schedule/runs → 分页行（store.query_runs 的返回形状：``rows``）。
 *  timeline 接口的字段才是 ``runs``，两处不同名——字段名以 runtime 实现为准。 */
export interface ScheduleRunsPage {
  ok?: boolean;
  date?: string;
  rows: ScheduleRun[];
  total?: number;
  page?: number;
  page_size?: number;
}

/** GET /api/schedule/timeline → 已执行 + 当天剩余计划点（§5.1）。 */
export interface ScheduleTimeline {
  ok?: boolean;
  runs: ScheduleRun[];
  planned: Array<{ task_id: string; task_name: string; at: number }>;
}

/** WS /api/ws/schedule 下行事件（§5.1）。载荷开放；收到即重拉数据。 */
export interface ScheduleWsEvent {
  type: "run_started" | "run_finished" | "task_updated" | "missed" | string;
  [k: string]: unknown;
}
