import type { McpAppResult } from "@/lib/mcpApps";

"use client";

import type { RelayResolution } from "../engine/relayQuestions";
import type { WorkflowRun } from "@/lib/types";
import { useChatT } from "./i18n";

import type { SourceItem } from "@/lib/api/knowledge";
export type { SourceItem };

/** 编辑类工具的展示 diff（tool.end 载荷独立字段，不进消息 content/模型
 * 上下文——editdiff.py 契约）。added/removed 是全量统计（不受截断影响）。 */
export type EditDiffPayload = {
  op: "edit" | "add" | "overwrite";
  path: string;
  text: string;
  added: number;
  removed: number;
  truncated: boolean;
};

export type CodeModeHeader = {
  runId: string;
  revision: number;
  innerCount: number;
  detailAvailable: boolean;
  purePython?: boolean;
  status?: string;
};

export type CodeModeStep = {
  evidence?: unknown;
  innerCallId: string;
  sequence: number;
  name: string;
  status?: string;
  argsPreview?: string;
  outputPreview?: string;
  previewTruncated?: boolean;
  dataPartial?: boolean;
  diff?: (Pick<EditDiffPayload, "text"> & Partial<EditDiffPayload>) | string;
  exitCode?: number;
  timedOut?: boolean;
  stdoutPreview?: string;
  stderrPreview?: string;
  revision?: number;
  phase?: number;
};

export type HistoryToolRef = { sessionId: string; key: string; lines: number; chars: number };

/** A notice has no destination until a runtime actually resumes the turn. */
export interface RecoveryLink {
  recoveryId: string;
  sourceTurnId: string;
  resumeTurnId?: string;
  backgroundOnly?: boolean;
}

export type Block =
  | { kind: "text"; text: string; relay_resolutions?: RelayResolution[]; requestId?: string }
  // `url` is set for user uploads (data URL). Code-generated images carry a
  // file-ledger `fileId` (+ mtime for cache-busting) resolved via imageUrl().
  | { kind: "image"; historyImage?: string; width?: number; height?: number; url?: string; fileId?: string; name?: string; mtime?: number }
  | { kind: "file"; fileId?: string; name: string; path?: string; fileKind?: string }
  // Slash-skill invocation (/name …): the persisted HumanMessage carries the
  // SKILL.md injection; history replay folds it into this chip + user request.
  | { kind: "skill"; name: string; text?: string }
  | { kind: "widget"; widgetKind: string; data: unknown; renderId?: string }
  // remote/peer：远端会话（remote_peer）转发回来的 ref.emit 专属标记——
  // refId 是对端机器上的路径，本机不存在，chip 走远端降级（提示而非装死）。
  // 历史投影（messages_ui 标签路径）不带该标记，靠 session.remote_peer 兜底。
  | { kind: "ref"; refKind: string; name: string; refId?: string;
      remote?: boolean; peer?: string }
  | { kind: "tool"; snapshot?: unknown; evidence?: unknown; id?: string; requestId?: string; name: string; content: string; pending: boolean; failed?: boolean; argsPreview?: string; argsStream?: string; backgroundTaskId?: string; diff?: EditDiffPayload; detail?: HistoryToolRef; mcpApp?: McpAppResult; executionMode?: "code_mode"; codeMode?: CodeModeHeader; codeModeSteps?: CodeModeStep[]; codeModeGapRevision?: number }
  // ask_user parked the turn on an ambiguity: the card REPLACES the pending
  // ask_user tool bubble (same tool-call id), and the tool's JSON result folds
  // back into status/answer on tool.end (a stop while parked → "skipped").
  // History replay rebuilds it from the checkpoint (api/messages_ui.py).
  // multi（契约 v2，2026-10-29）：一次 ask 携带多个独立问题（questions[]），
  // 每题自己的 options；answered 后每题的答案挂在子题上。
  | { kind: "question"; id?: string; qid?: string; relayOutcome?: RelayResolution["outcome"]; requestId?: string; question: string; header?: string;
      options: string[]; allowFreeText: boolean;
      resolved_elsewhere?: boolean; outcome?: RelayResolution["outcome"];
      status: "pending" | "answered" | "skipped" | "resolved";
      answer?: string; optionIndex?: number | null;
      multi?: boolean; closedRows?: Record<number, RelayResolution["outcome"]>; questions?: QuestionSub[] }
  | { kind: "thinking"; text: string }
  // One Responses summary per model request. History has the same request ID;
  // older sidecars send a single turn-wide snapshot without an ID.
  | { kind: "reasoning_summary"; requestId?: string; parts: { id: string; text: string }[];
      revision?: number; receiving?: boolean }
  | { kind: "workflow"; run: WorkflowRun }
  // WorldState change announcements (docs/design/world-state-plan.md §7):
  // centered system rows in the transcript ("context chips").
  // 事件契约（i18n-design.md §3）：runtime 可附 i18n_key（dot 路径）+ params，
  // 渲染时翻译（ContextBlocks）；历史重放只有成品 text，原样直显。
  | { kind: "context"; text: string;
      i18n_key?: string; params?: Record<string, string | number> }
  // turn 级耗时+token（turn 右下角小字）：engine 收尾写 session turns.jsonl，
  // history 投影按 bubble 内最后一条 AIMessage id 对齐；live 值由前端计时/
  // usage 聚合，message.end 的 payload.meta 定格后转成同款 block。
  // t0Ms 仅 live 阶段存在（组件据此每秒自跳）；定格/投影版带 elapsedS。
  | { kind: "turn_meta"; elapsedS?: number; t0Ms?: number;
      inputTokens?: number; outputTokens?: number; contextTokens?: number; calls?: number;
      cacheReadTokens?: number; cacheCreationTokens?: number; reasoningTokens?: number;
      completion?: { status: "done" | "failed" | "unknown"; summary?: string;
        conflicts?: string[]; claims?: string[]; evidence?: unknown[] } }
  // Successful dev-swap receipt in the initiating session (live only).
  | { kind: "devswap_result"; runId: string; elapsedS?: number | null }
  // ---- LLM 请求级可观测（T3：llm.request / llm.response 事件对）----
  // 每次物理尝试一条紧凑行内条目，按 (reqId, attempt) 配对合并：request 建
  // pending 行（「请求中…」），response **原地**补耗时/token/成败——不渲染成
  // 两条。reqId 在同一次逻辑请求的多次重试间稳定，attempt 逐次递增（>1 显示
  // 重试角标）。error 只带异常**类型名**（后端两层白名单，prompt/密钥不进
  // 事件）；error==="interrupted" 是前端哨兵值（turn 中止/失败时
  // closePendingBlocks 定格 pending 行，中性灰显示，不算模型失败）。
  // live-only（不落 checkpoint，同 subagent_spawn 先例）：reload 后行消失，
  // turn 级总量仍由 turn_meta 承载。
  | { kind: "llm_call"; reqId: string; attempt: number;
      model?: string; provider?: string; messagesCount?: number;
      pending: boolean; ok?: boolean; error?: string; elapsedMs?: number;
      inputTokens?: number; outputTokens?: number; totalTokens?: number;
      cacheReadTokens?: number }
  // Answer provenance (docs/citations-design.md): wiki pages / web sources the
  // model cited. Server emits this on history replay; live text blocks are
  // parsed client-side (the trailing <ginno_citations> block is machine meta).
  | { kind: "sources"; items: SourceItem[] }
  // Mid-turn steering (docs/steering-design.md §4.2): a message the user sent
  // while the turn was running, absorbed at a tool-batch boundary. It renders
  // as a full-width band INSIDE the assistant bubble it interrupted — one turn
  // is one bubble, and the band is that injection point made visible. Claude
  // Code shows the same thing as a full-width highlight (changelog 2.1.181).
  // Attachments ride the band (steer-attachments v2). Both the live absorbed
  // band (ChatStream) and the server's replay summary use this shape: images
  // carry a display URL (data URL) when available, files a name (+ optional
  // id/path/kind). Kept tolerant — a summary may omit the image payload.
  | { kind: "steer"; text: string; relay_resolutions?: RelayResolution[]; steerId?: string | null; injectedAt?: number;
      images?: SteerBandImage[]; files?: SteerBandFile[] }
  // ---- subagent（subagent-design.md §6.3，P1 web 侧）----
  // 发起卡片：由 subagent.spawned WS 事件驱动（live 追加，不持久化——持久层
  // 里的 spawn_subagent 工具气泡仍然可见）。状态从 store 的会话元数据实时读。
  | { kind: "subagent_spawn"; sessionId: string; goal: string; constraints?: string;
      acceptance?: string; title?: string; depth?: number;
      origin?: "user" | "agent"; spawnedAt?: number }
  // 结果卡片：由注入的 <ginno_subagent_result> 消息（历史重放折行）与
  // subagent.status 终态事件（live 追加）驱动。
  | { kind: "subagent_result"; sessionId: string; goal?: string; summary: string;
      error?: string }
  // 清单状态卡：注入的 <ginno_plan_update> 信封（plan-orchestration §4/§8
  // P3）折成专用卡——去抖合流的条目状态简报，区别于子代理结果卡。
  | { kind: "plan_update"; planId: string; text: string;
      // 渲染期由 reportFold.foldReportRows 盖上的时间线进度（不入持久层）。
      progress?: { planId: string; done: number; failed: number; stopped: number; total: number | null } }
  // 任务简报卡片：子会话首条消息是 <ginno_subagent_brief> 原文（后接报告
  // 格式与输出纪律两段附录），历史重放折成卡片，避免裸 XML 长文刷屏。
  | { kind: "subagent_brief"; goal: string; constraints?: string;
      acceptance?: string; fork?: boolean; extra?: string; persona?: string;
      notes?: string }
  // ---- worker 协议（worker-protocol-design.md §7，P1 web 侧）----
  // 员工回传卡：watch 订阅的终态/ digest 注入 <ginno_worker_result> 信封
  // 折成专用卡（区别于子代理结果卡：带派发来源 from 与 digest 标识）。
  | { kind: "worker_result"; sessionId: string; msgId?: string; from?: string; status?: string;
      goal?: string; summary: string; digest?: boolean;
      viaFile?: boolean; filePath?: string }
  // steerId is present on mid-turn assignments, even if a legacy row has no ID.
  | { kind: "worker_assign"; fromSessionId: string; from?: string; goal: string;
      constraints?: string; acceptance?: string; steerId?: string | null }
  // 后台任务事件注入（background-tasks-design §5/评审决策 4）：完成/healthy/
  // watch/停止的合成消息是模型侧输入，UI 只出这一行极薄标记——完整状态由
  // 同 transcript 里 bg_run 的常驻 TaskCard 承载（toolBlocks 特判渲染）。
  // ev: finished|stopped|timeout|interrupted|failed_to_start|healthy|watch。
  | { kind: "task_event"; taskId: string; ev: string; title?: string; legacyResume?: boolean; recovery?: RecoveryLink;
      exit?: number | null; dur?: string; log?: string }
  // 拆分方案卡片（P2 共享契约 1/2）：由 subagent.plan WS 事件驱动（live 追加，
  // 不持久化——未确认的方案没有落 checkpoint 的意义）。组件本体在
  // subagentPlanCard.tsx（本文件已超 1600 行，卡片不再往里塞）。
  | { kind: "subagent_plan"; planId: string; task: string;
      subtasks: import("@/lib/types").SubagentPlanSubtask[];
      agentTypes?: { name: string; description?: string }[];
      status: "pending" | "confirmed" | "cancelled" };

/** 子代状态点（契约用 emoji：🟢 running / ⏳ waiting / ✅ done / ⚠ failed / ⛔ stopped）。
 *  侧栏行与卡片共用同一份映射。 */
export const SUBAGENT_STATUS_META: Record<
  string,
  { glyph: string; label: string; color: string }
> = {
  running: { glyph: "🟢", label: "Running", color: "#22c55e" },
  waiting: { glyph: "⏳", label: "Waiting on subtask", color: "#eab308" },
  // 瞬态：finalize 收到报告、compress_report 开启时压缩中（终态事件很快覆盖，
  // 不落 meta）。桶归 running（见 subagentStatusBucket）。
  summarizing: { glyph: "🗜️", label: "Compressing report", color: "#eab308" },
  done: { glyph: "✅", label: "Completed", color: "#22c55e" },
  failed: { glyph: "⚠️", label: "Failed", color: "#ef4444" },
  stopped: { glyph: "⛔", label: "Stopped", color: "#71717a" },
};

export function subagentStatusMeta(status?: string) {
  return SUBAGENT_STATUS_META[status ?? ""] ?? SUBAGENT_STATUS_META.running;
}

/** 状态三档分桶（2026-10-12 收纳优化）：waiting 并入运行中、stopped 并入
 *  失败（被中止同样无产出）。侧栏子树折叠与主对话委派卡共用同一组桶
 *  ——「运行中 / 失败 / 成功」各为一节，各自独立折叠；行内 glyph 仍保留
 *  五态原貌，桶只是收纳粒度。 */
export type SubagentBucket = "running" | "failed" | "done";

export function subagentStatusBucket(status?: string): SubagentBucket {
  if (status === "failed" || status === "stopped") return "failed";
  if (status === "done") return "done";
  return "running"; // running / waiting / 未知
}

/** 会话行的三档分桶：subagent 走 status；delegation 回放没有 subagent
 *  status，按 stop_reason 折算（与结果卡同一套终态判定）。注意
 *  stop_reason 在运行期就是字面量 "running"（create_delegation 建骨架
 *  时写入，终态才是 success/error/timeout）——非终态一律运行中，否则
 *  正在跑的委托会被误进「已完成」（2026-10-12 用户实测报告）。 */
export function subagentSessionBucket(s: {
  type?: string | null;
  subagent?: { status?: string } | null;
  stop_reason?: string | null;
}): SubagentBucket {
  if (s.type === "delegation") {
    const stop = s.stop_reason ?? "";
    if (!stop || stop === "running") return "running";
    return stop === "error" || stop === "timeout" ? "failed" : "done";
  }
  return subagentStatusBucket(s.subagent?.status);
}

/** 是否真在运行（2026-11-15 空闲动画治理）：waiting 停车态不算 live——
 *  鸭图标对这些态静态化，只有真 running 才挂无限动画。delegation 运行期
 *  stop_reason 是字面量 "running"（见 subagentSessionBucket 注释），缺失
 *  视为遗留数据→静态，避免僵尸委托永久转动画。 */
export function subagentSessionLive(s: {
  type?: string | null;
  subagent?: { status?: string } | null;
  stop_reason?: string | null;
}): boolean {
  if (s.type === "delegation") return s.stop_reason === "running";
  return s.subagent?.status === "running";
}

/** 桶的固定渲染序：运行中（活）→ 失败（要人看）→ 成功（归档）。 */
export const SUBAGENT_BUCKET_ORDER: SubagentBucket[] = ["running", "failed", "done"];

/** 状态枚举的展示标签：chat.status.* 命中即译；未识别的状态回退 meta 的
 *  英文标签（SUBAGENT_STATUS_META 的导出形状不变——侧栏等外部使用方仍读它）。 */
export function useStatusLabel() {
  const { tr } = useChatT();
  return (status?: string) => {
    const key = `status.${status ?? ""}`;
    return tr.has(key) ? tr(key) : subagentStatusMeta(status).label;
  };
}

export type WorkerAssignBlock = Extract<Block, { kind: "worker_assign" }>;

export type SubagentCardBlock =
  | Extract<Block, { kind: "subagent_spawn" }>
  | Extract<Block, { kind: "subagent_result" }>
  | Extract<Block, { kind: "subagent_brief" }>
  | Extract<Block, { kind: "worker_result" }>
  | WorkerAssignBlock;

/** One attachment chip shown inside a steer band. */
export type SteerBandImage = {
  name?: string;
  url?: string;
  data?: string;
  mediaType?: string;
  media_type?: string;
};
export type SteerBandFile = { id?: string; name: string; path?: string; kind?: string };

export type QuestionBlock = Extract<Block, { kind: "question" }>;

/** 多问题卡的单个子题：pending 时带 options；answered 后回填 answer。 */
export type QuestionSub = {
  question: string;
  header?: string | null;
  options: string[];
  allowFreeText: boolean;
  answer?: string;
  optionIndex?: number | null;
  skipped?: boolean;
};
