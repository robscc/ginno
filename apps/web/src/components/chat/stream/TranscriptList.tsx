"use client";

// TranscriptList — 消息列表渲染段（自 ChatStream.tsx 机械拆出，渲染逐字一致）：
// 系统行（context chips / 子代理卡片 / 拆分方案卡）、steer 带、用户气泡、
// 错误卡与 assistant 气泡的整段 map。委派卡折叠、handoff 分隔与「最后一条
// 可重试」判定也随渲染段搬到这里（同一 render 期计算，行为不变）。

import { memo, type ComponentProps, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { HistoryTarget } from "@/lib/api/sessions";
import type { MutableRefObject, RefObject } from "react";
import { AlertCircle, Loader2 } from "lucide-react";
import { pushNotice } from "@/lib/notice";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import {
  ContextBlocks,
  InnerBlocks,
  SteerBand,
  SubagentBlocks,
  UserBlocks,
  LastwordsCard,
  type Block,
} from "@/components/chat/blocks";
import { isTaskReceipt, TaskEventBand, TaskEventBubbles } from "../TaskCard";
import { PlanUpdateCard, WorkerAssignBubbles } from "../blocks/subagentCards";
import { isWorkerAssignment } from "../blocks/subagentParse";
import { foldReportRows, isReportRow, reportAttention } from "../blocks/reportFold";
import { SubagentPlanCard } from "../subagentPlanCard";
import { TeamReplyCard, requestOpenMemberWorkspace } from "../TeamReplyCard";
import { stashOpenMemberIntent } from "@/components/team/openMemberIntent";
import { useRouter } from "next/navigation";
import { messageForActions } from "../mcpApps/pageReference";
import {
  AssistantBubble,
  ErrorCard,
  HandoffDivider,
  MessageActions,
  TurnIdChip,
} from "../streamCards";
import { recoveryGroups } from "./recoveryGroups";
import type { ChatMsg } from "../streamCore";
import { transcriptRowKeys } from "@/lib/sessionFind";
import { transcriptRenderKeys } from "./transcriptReading";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import type { SessionGuidance } from "../delegated/DelegatedGuideDialog";
import { DelegatedMessageActions } from "../delegated/DelegatedMessageActions";
import { useMarkdownFileLinks } from "./useMarkdownFileLinks";
import type { AgentConfig, SessionMeta } from "@/lib/types";
import { useTranscriptWindow } from "./useTranscriptWindow";
import { autoSavedNoticeKey, autoSavedNoticeKeyText, claimAutoSavedNotice } from "@/lib/memoryP1Panel";
import type { HistoryReadOptions } from "../engine/history";
import { AnalyzeSessionBar, RememberMessageActions, useRememberPolicy, type RememberContext } from "./RememberMessageActions";
import {
  addRememberedTurn,
  automaticReviewKey,
  buildUserIdByTurn,
  canRememberMessage,
  markForEvent,
  SETTINGS_MEMORY_PATH,
  resolveRememberClient,
  type MemoryChangedDetail,
} from "./rememberMessage";

function isIndependentEvent(block: Block): block is Extract<Block, { kind: "task_event" | "plan_update" }> {
  return block.kind === "task_event" || block.kind === "plan_update";
}

function IndependentEvents({ blocks }: { blocks: Block[] }) {
  return blocks.map((block, index) => !isIndependentEvent(block) ? null : (
    block.kind === "task_event"
      ? <TaskEventBand key={`task-${block.taskId}-${index}`} block={block} />
      : <PlanUpdateCard key={`plan-${block.planId}-${index}`} block={block} blockIndex={index} />
  ));
}

/** One projection for both find and transcript rendering, with original row addresses
 * preserved for windowing. Find row keys also cover replay rows without a message id. */
export function useTranscriptProjection(messages: ChatMsg[], sessionId?: string) {
  const g = useGinno();
  // 回报折叠（方案 A，2026-11-25）：紧跟助手消息的子代理结果/清单更新并入该
  // 消息尾部，与它的工具步骤合成同一个「执行过程」折叠组；失败、停止、等待
  // 回答的留在组外。纯逻辑在 reportFold（vitest 覆盖），行数与顺序不变，所以
  // 窗口化、分片挂载和消息锚点照旧按原列表寻址。
  const planItemsById = useMemo(() => {
    const byId = new Map<string, number>();
    for (const plan of g.plansBySession[sessionId ?? ""] ?? []) {
      byId.set(plan.plan_id, plan.items.length);
    }
    return byId;
  }, [g.plansBySession, sessionId]);
  const folded = useMemo(() => {
    const childStatus = new Map(g.sessions.map((s) => [s.id, s.subagent?.status]));
    return foldReportRows(messages, {
      attention: (block) =>
        reportAttention(
          block,
          block.kind === "subagent_result" ? childStatus.get(block.sessionId) : undefined,
        ),
      planTotal: (planId) => planItemsById.get(planId) ?? null,
    });
  }, [messages, g.sessions, planItemsById]);
  const rowKeys = useMemo(() => transcriptRowKeys(messages), [messages]);
  return useMemo(() => ({ folded, rowKeys }), [folded, rowKeys]);
}

// Only event handlers use this indirection. Publish callbacks on commit so a
// suspended render cannot redirect clicks. Change identity across sessions.
function useSessionEvent<Args extends unknown[]>(sessionId: string | undefined, handler: ((...args: Args) => void) | undefined) {
  const current = useRef({ sessionId, handler });
  useLayoutEffect(() => { current.current = { sessionId, handler }; }, [sessionId, handler]);
  return useCallback((...args: Args) => {
    if (current.current.sessionId === sessionId) current.current.handler?.(...args);
  }, [sessionId]);
}

export function TranscriptList({
  messages,
  projection,
  session,
  liveId,
  running,
  compacting,
  serverRunning,
  wsStatus,
  parked,
  decideSubagentPlan,
  answerQuestion,
  editResend,
  dismissFailed,
  retryFailed,
  retryError,
  retryFromCheckpoint,
  dismissContext,
  scrollRef,
  stickRef,
  resetTranscriptWindowRef,
  transcriptScrollInputRef,
  onWindowEndChange,
  hasOlderHistory,
  canConfirmReading,
  readingReady,
  unread,
  loadHistory,
  delegationActions,
  sendSessionText,
}: {
  messages: ChatMsg[];
  projection: ReturnType<typeof useTranscriptProjection>;
  session: SessionMeta | null;
  liveId: string | null;
  running: boolean;
  compacting: boolean;
  serverRunning: boolean;
  /** 本会话 WS 连接状态（ChatStream）：传给 live 气泡的等待行——断线期间
   *  改报连接中断，而不是让「等待下一轮」秒表空转。 */
  wsStatus?: "connecting" | "live" | "reconnecting" | "offline";
  /** turn 停车中（权限/提案/pending 问题）：抑制 live 气泡的「等待下一轮」
   *  行——停车由停靠卡/问题卡当信号，等待行空转会误导。 */
  parked?: boolean;
  decideSubagentPlan: (
    planId: string,
    decision: "confirm" | "cancel",
    subtasks?: import("@/lib/types").SubagentPlanSubtask[],
  ) => void;
  answerQuestion: (id: string, answer: string, optionIndex: number | null, skip: boolean) => void;
  editResend: (msgId: string) => void;
  dismissFailed: (msgId: string) => void;
  retryFailed: (msgId: string) => void;
  retryError: (msgId: string) => void;
  retryFromCheckpoint: (msgId: string) => void;
  /** Hide one system notice in the current transcript. */
  dismissContext?: (msgId: string, block: Extract<Block, { kind: "context" }>) => void;
  scrollRef: RefObject<HTMLDivElement | null>;
  stickRef: MutableRefObject<boolean>;
  resetTranscriptWindowRef: MutableRefObject<(() => void) | null>;
  transcriptScrollInputRef: MutableRefObject<((forward?: boolean, home?: boolean) => void) | null>;
  onWindowEndChange: (hasLater: boolean) => void;
  hasOlderHistory: boolean;
  readingReady: boolean;
  unread: boolean;
  canConfirmReading: (sid: string) => boolean;
  loadHistory: (sid: string, target?: string, options?: HistoryReadOptions) => Promise<HistoryTarget | null>;
  delegationActions?: { mandates: DelegatedSnapshot[]; guide: (selection: SessionGuidance) => void };
  /** 「记住」选 Hindsight 方向时发送一次性 `/remember` 消息（契约 §4.3，走既有发送管线） */
  sendSessionText?: (sessionId: string, text: string) => void;
}) {
  const g = useGinno();
  const tc = useTranslations("chat");
  const router = useRouter();
  const openFile = useMarkdownFileLinks(session);
  const handleFile = useSessionEvent(session?.id, openFile);
  const onFileLink = openFile ? handleFile : undefined;
  const sid = session?.id;
  const onAnswer = useSessionEvent(sid, answerQuestion);
  const onDecide = useSessionEvent(sid, decideSubagentPlan);
  const onDismiss = useSessionEvent(sid, dismissContext);
  const onEdit = useSessionEvent(sid, editResend);
  const onDelete = useSessionEvent(sid, dismissFailed);
  const onRetry = useSessionEvent(sid, retryFailed);
  const onRetryError = useSessionEvent(sid, retryError);
  const onCheckpoint = useSessionEvent(sid, retryFromCheckpoint);
  const onGuide = useSessionEvent(sid, delegationActions?.guide);
  const mandates = delegationActions?.mandates;
  const delegation = useMemo(() => mandates && ({ mandates, guide: onGuide }), [mandates, onGuide]);
  const send = useSessionEvent(sid, sendSessionText);
  const sendText = sendSessionText ? send : undefined;
  const { folded, rowKeys } = projection;
  const rows = folded.rows;
  const renderKeys = useMemo(() => transcriptRenderKeys(messages, rowKeys, sid), [messages, rowKeys, sid]);
  const onInspectProcess = useCallback(() => {
    if (stickRef) stickRef.current = false;
  }, [stickRef]);
  const agentById = (id?: string | null) => g.agents.find((a) => a.id === id) ?? null;
  // Only the LAST failed/error bubble is retryable — re-invoking earlier ones
  // would re-insert stale user messages out of order in the server history.
  const lastRetryableId = messages.reduce<string | null>(
    (last, m) => ((m.status === "failed" || m.error) && m.sendPayload ? m.id : last),
    null,
  );
  // 最后一个 assistant 气泡：dev-swap 进度行（§4）在发起 turn 已结束
  // （非 streaming）时也挂在尾部持续显示，靠 isTail 定位。
  const lastAssistantId = messages.reduce<string | null>(
    (last, m) => (m.role === "assistant" && !m.error ? m.id : last),
    null,
  );
  // 委派状态 2026-10-13 由运行页签的 SubagentBoard 展示：转录流
  // 不再渲染 subagent_spawn 卡（组卡/单卡都不出）——清单模式的重复展示由此
  // 消除；结果卡/简报卡保留（职责不同）。

  // C+ 方案②「X 接手」分隔线：与上一条 agentId 已知的 assistant 气泡不同
  // agent 时插入。旧会话无标记（两侧任一 agentId 为空）自动跳过，不渲染。
  const handoffBefore: Record<number, true> = {};
  {
    let lastKnown: string | null = null;
    messages.forEach((m, i) => {
      if (m.role !== "assistant" || m.error) return;
      if (m.agentId && lastKnown && m.agentId !== lastKnown) handoffBefore[i] = true;
      if (m.agentId) lastKnown = m.agentId;
    });
  }

  // ── 记忆 P1「记住」（契约 §5/§6）──
  // 回合键 = 用户行 id（历史投影里 id == turnId）；助手行按所属回合回传。
  const userIdByTurn = useMemo(() => buildUserIdByTurn(messages), [messages]);
  const rememberClient = useMemo(() => resolveRememberClient(), []);
  const currentSessionId = session?.id ?? null;
  const rememberPolicy = useRememberPolicy({ agentId: session?.agent_id ?? null, sessionId: currentSessionId ?? "", client: rememberClient });
  const [rememberedKeys, setRememberedTurns] = useState<ReadonlySet<string>>(() => new Set());
  const [pendingKeys, setPendingTurns] = useState<ReadonlySet<string>>(() => new Set());
  const prefix = `${currentSessionId ?? ""}:`;
  const inSession = useCallback((keys: ReadonlySet<string>) =>
    new Set([...keys].filter((key) => key.startsWith(prefix)).map((key) => key.slice(prefix.length))), [prefix]);
  const rememberedTurns = useMemo(() => inSession(rememberedKeys), [inSession, rememberedKeys]);
  const pendingTurns = useMemo(() => inSession(pendingKeys), [inSession, pendingKeys]);
  // 自动变更通知：别的端 / 别的窗口的 capture（已落条目）与 propose（进待审，含自动提炼）都只给对应回合
  // 打内联标记，不弹 toast（toast 以自己的 HTTP 结果为准）。
  useEffect(() => {
    const onChanged = (event: Event) => {
      const ev = (event as CustomEvent<Partial<MemoryChangedDetail>>).detail ?? {};
      const reviewKey = automaticReviewKey(ev, session?.agent_id);
      if (reviewKey && session?.type === "main") {
        pushNotice("info", tc("remember.autoReview"), { source: "general", dedupeKey: reviewKey });
      }
      // 全自动落库通知：只报条数不带正文；同一智能体的同一次后台运行在所有会话里只提示一次（跨会话去重），
      // 别的智能体的运行不在这个会话里出现（会话隔离）。
      const autoKey = autoSavedNoticeKey(ev, session?.agent_id);
      if (autoKey && session?.type === "main" && claimAutoSavedNotice(autoKey)) {
        const n = autoSavedNoticeKeyText(ev);
        const agentId = session.agent_id as string;
        pushNotice("info", tc(`remember.${n.key}`, { count: n.count, pending: n.pending }), {
          source: "general", dedupeKey: autoKey,
          action: { label: tc("remember.goSettings"), onClick: () => router.push(SETTINGS_MEMORY_PATH(agentId)) },
        });
      }
      const mark = markForEvent(ev, currentSessionId, null);
      if (!mark) return;
      const add = mark.kind === "saved" ? setRememberedTurns : setPendingTurns;
      add((prev) => addRememberedTurn(prev, prefix + mark.turnId));
    };
    window.addEventListener("ginno:memory-changed", onChanged);
    return () => window.removeEventListener("ginno:memory-changed", onChanged);
  }, [currentSessionId, prefix, router, session?.agent_id, session?.type, tc]);
  const onRemembered = useCallback((turn: string) => setRememberedTurns((prev) => addRememberedTurn(prev, prefix + turn)), [prefix]);
  const onPending = useCallback((turn: string) => setPendingTurns((prev) => addRememberedTurn(prev, prefix + turn)), [prefix]);
  // 当前会话可分析的用户回合数（有 id 的用户行）：0 时不出「立即分析」入口
  const analyzableTurns = useMemo(
    () => new Set(messages.filter((m) => m.role === "user" && (m.turnId ?? m.id)).map((m) => m.turnId ?? m.id)).size, [messages]);
  const sessionAgentId = session?.agent_id ?? null;
  const sessionType = session?.type;
  const memoryMode = session?.memory_mode;
  const agentName = g.agents.find((a) => a.id === sessionAgentId)?.name ?? "";
  const rememberContext = useMemo<RememberContext>(() => ({
    sessionId: currentSessionId ?? "",
    agentId: sessionAgentId,
    agentName,
    sessionType,
    memoryMode,
    client: rememberClient,
    policy: rememberPolicy,
    sendText,
  }), [currentSessionId, sessionAgentId, sessionType, memoryMode, agentName, rememberClient, rememberPolicy, sendText]);
  const remember = useMemo(() => ({ context: rememberContext, rememberedTurns, pendingTurns, onRemembered, onPending }),
    [rememberContext, rememberedTurns, pendingTurns, onRemembered, onPending]);

  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState(false);
  const { rendered, earlier, later, move, moveAfterLoad, dividerBefore } = useTranscriptWindow({
    sessionId: session?.id, messages, folded, rowKeys, scrollRef, stickRef,
    progress: {
      ready: readingReady, canConfirm: canConfirmReading, clearUnread: g.clearSessionUnread,
      unread,
    },
    resetTranscriptWindowRef, transcriptScrollInputRef, onWindowEndChange, loadHistory,
  });
  const historyButton = "rounded-full border border-line bg-card px-3 py-1 text-[11px] text-muted transition-colors hover:bg-elev focus-visible:outline focus-visible:outline-violet";

  return (
    <>
      {/* 记忆 P1：当前会话「立即分析」入口（与单条「记住」并列；契约 §4.1 distill trigger=history） */}
      <AnalyzeSessionBar context={rememberContext} analyzableTurns={analyzableTurns} running={liveId !== null} />
      {(earlier > 0 || hasOlderHistory) && (
        <div className="my-3 flex justify-center">
          <button type="button" className={historyButton} data-testid="load-earlier"
            disabled={loadingOlder}
            onClick={async (event) => {
              const focus = event.currentTarget === document.activeElement;
              if (earlier >= 60 || !hasOlderHistory || !session) {
                move(-1, focus);
                return;
              }
              setLoadingOlder(true);
              setOlderError(false);
              const reposition = moveAfterLoad(focus);
              try { await loadHistory(session.id); }
              catch { reposition(); setOlderError(true); }
              finally { setLoadingOlder(false); }
            }}>
            ↑ {loadingOlder ? tc("history.loading") : olderError ? tc("history.retryEarlier") :
              hasOlderHistory ? tc("history.earlier") : tc("loadEarlier", { hidden: earlier })}
          </button>
        </div>
      )}
      {recoveryGroups(rows, rendered).map((group) => {
        const joined = group.length > 1;
        const segments = group.map(({ index: rowIndex, echo, notice, receipt }, position) => {
          const m = rows[rowIndex];
          return <TranscriptRow key={renderKeys[rowIndex]} m={m} rowKey={rowKeys[rowIndex]}
            joined={joined} resumed={position > 0} receipt={receipt} handoff={handoffBefore[rowIndex]}
            notice={notice === undefined ? undefined : rows[notice]} noticeKey={notice === undefined ? undefined : rowKeys[notice]}
            echo={echo === undefined ? undefined : rows[echo]} echoKey={echo === undefined ? undefined : rowKeys[echo]}
            agent={agentById(m.agentId)} sessionId={sid} subagent={session?.type === "subagent" ? session : undefined}
            liveId={liveId} running={running} questionLive={(liveId !== null || serverRunning) && session?.type !== "channel"}
            compacting={compacting && m.id === liveId} wsStatus={wsStatus} parked={parked}
            isTail={m.id === lastAssistantId} retryable={m.id === lastRetryableId}
            onFileLink={onFileLink} onInspectProcess={onInspectProcess} onAnswer={onAnswer}
            decideSubagentPlan={onDecide} dismissContext={dismissContext ? onDismiss : undefined}
            editResend={onEdit} dismissFailed={onDelete} retryFailed={onRetry} retryError={onRetryError}
            retryFromCheckpoint={onCheckpoint} delegationActions={delegation} remember={remember}
            userId={userIdByTurn.get(m.turnId ?? "")} />;
        });
        const item = joined ? (
          <div key={renderKeys[group[0].index]} data-message-bubble="assistant" data-recovery-group
            className="min-w-0 rounded-xl border border-line bg-card px-3.5 py-2.5">
            {segments}
          </div>
        ) : segments[0];
        if (!dividerBefore || !group.some(({ index }) => rowKeys[index] === dividerBefore)) return item;
        return [
          <div key="reading-divider" data-reading-divider role="separator" aria-label={tc("newContent")}
            className="-my-2 flex select-none items-center gap-3 text-meta text-muted">
            <span className="h-px flex-1 bg-line2" />{tc("newContent")}<span className="h-px flex-1 bg-line2" />
          </div>, item,
        ];
      })}
      {later > 0 && (
        <div className="my-3 flex justify-center">
          <button type="button" className={historyButton} data-testid="load-later"
            onClick={(event) => move(1, event.currentTarget === document.activeElement)}>
            ↓ {tc("loadLater", { hidden: later })}
          </button>
        </div>
      )}
    </>
  );
}

// Pass only this row's projection. Window, search and recovery still address the
// original physical rows, even when a recovery segment shares a bubble.
type RowProps = Pick<ComponentProps<typeof TranscriptList>,
  "liveId" | "running" | "compacting" | "wsStatus" | "parked" | "decideSubagentPlan" | "dismissContext" |
  "editResend" | "dismissFailed" | "retryFailed" | "retryError" | "retryFromCheckpoint" | "delegationActions"> & {
  m: ChatMsg;
  rowKey: string;
  joined: boolean;
  resumed: boolean;
  receipt?: number;
  notice?: ChatMsg;
  noticeKey?: string;
  handoff?: boolean;
  echo?: ChatMsg;
  echoKey?: string;
  agent: AgentConfig | null;
  sessionId?: string;
  subagent?: SessionMeta;
  questionLive: boolean;
  isTail: boolean;
  retryable: boolean;
  onFileLink: ComponentProps<typeof AssistantBubble>["onFileLink"];
  onInspectProcess: () => void;
  onAnswer: ComponentProps<typeof TranscriptList>["answerQuestion"];
  remember: Omit<ComponentProps<typeof RememberMessageActions>, "message" | "userIdByTurn">;
  userId?: string;
};

const TranscriptRow = memo(function TranscriptRow({
  m, rowKey, joined, resumed, receipt, handoff, echo, echoKey, notice, noticeKey, agent, sessionId, subagent,
  liveId, running, questionLive, compacting, wsStatus, parked, isTail, retryable,
  onFileLink, onInspectProcess, onAnswer, decideSubagentPlan, dismissContext, editResend,
  dismissFailed, retryFailed, retryError, retryFromCheckpoint, delegationActions, remember, userId,
}: RowProps) {
  const actionMessage = useMemo(() => messageForActions(m), [m]);
  const unconfirmed = m.failReason === "unconfirmed";
  const bubbleBlocks = useMemo(() => receipt ? m.blocks.slice(receipt) : m.blocks, [receipt, m.blocks]);
  const tc = useTranslations("chat");
  const router = useRouter();
  // chat 域翻译；tr 为动态 key（failReason 稳定 key、状态枚举等）收敛后的
  // string 签名版本，存在性用 has 前置校验（理由见 blocks.tsx useChatT）。
  const tr = tc as unknown as {
    (key: string, values?: Record<string, string | number>): string;
    has(key: string): boolean;
  };
  // failReason 存稳定 key（attemptSend / engine 写入），渲染时翻译；
  // 未识别的值（未来来源）原样显示。
  const failText = (fr?: string) =>
    fr ? (tr.has(`sendFailed.${fr}`) ? tr(`sendFailed.${fr}`) : fr) : tc("sendFailed.unknownReason");

  const rememberActions = () => {
    if (m.teamReply || !sessionId) return null;
    const key = m.role === "user" ? (m.turnId ?? m.id) : (userId ?? m.turnId);
    if (!canRememberMessage(m, liveId) && !(key && (remember.rememberedTurns.has(key) || remember.pendingTurns.has(key)))) return null;
    // RememberMessageActions only looks up this message's turn.
    const userIdByTurn = new Map<string, string>();
    if (m.turnId && userId !== undefined) userIdByTurn.set(m.turnId, userId);
    return <RememberMessageActions {...remember} message={actionMessage} userIdByTurn={userIdByTurn} />;
  };
  const findAnchor = {
    "data-find-row": rowKey,
    "data-msg-id": m.id || undefined,
    tabIndex: -1,
  };
  return m.role !== "assistant" && m.blocks.length > 0 && m.blocks.every(isWorkerAssignment) ? (
    <div key={rowKey} {...findAnchor}>
      <WorkerAssignBubbles blocks={m.blocks} />
    </div>
  ) : m.role !== "assistant" && m.blocks.length > 0 && m.blocks.every(isTaskReceipt) ? (
    <div key={rowKey} {...findAnchor} className="min-w-0">
      <TaskEventBubbles blocks={m.blocks} />
    </div>
  ) : isReportRow(m) ? (
    // 带回报的系统行：走与助手气泡同一个折叠渲染器——没挂靠到助手消息的
    // 回报串在这里自成一行「执行过程」，需要用户处理的卡留在组外；与员工
    // 回传等合并在一条的回报，实时与回放因此折得一样。
    // Keep the normal gap around messages. Adjacent standalone reports
    // share 4px (transcript gap-5 minus 4 units), with 32px hit targets.
    <div key={rowKey} {...findAnchor} data-report-row=""
      className="mx-auto w-full max-w-[85%] [&>[data-process-fold]]:my-0 [&+[data-report-row]]:-mt-4">
      <InnerBlocks blocks={m.blocks} foldProcess onFileLink={onFileLink} onInspectProcess={onInspectProcess} />
    </div>
  ) : m.role === "system" ? (
    <div key={rowKey} {...findAnchor} className="flex flex-col items-center gap-2">
      <ContextBlocks
        blocks={m.blocks}
        onDismiss={
          dismissContext
            ? (block) => dismissContext(m.id, block)
            : undefined
        }
      />
      {/* 拆分方案卡片（P2）与子代理结果卡：与 context chips 同层——不是
          任何一方的气泡，是事件驱动的系统行。subagent_spawn 卡已停渲染
          （运行页签的 SubagentBoard 接管，见文件头注释）。 */}
      <div className="flex w-full max-w-[85%] flex-col gap-2">
        <IndependentEvents blocks={m.blocks} />
        {m.blocks
          .filter((b): b is Extract<Block, { kind: "subagent_plan" }> => b.kind === "subagent_plan")
          .map((b) => (
            <SubagentPlanCard key={b.planId} block={b} onDecide={decideSubagentPlan} />
          ))}
        <SubagentBlocks
          sourceBlocks={m.blocks}
          blocks={m.blocks.filter(
            (b): b is Extract<Block, { kind: "subagent_result" }> =>
              b.kind === "subagent_result",
          )}
        />
        {/* worker 协议信封卡（live 吸收路径 handle.ts 折出的 system 行） */}
        <SubagentBlocks
          sourceBlocks={m.blocks}
          blocks={m.blocks.filter(
            (
              b,
            ): b is Extract<
              Block,
              { kind: "worker_result" | "worker_assign" }
            > =>
              b.kind === "worker_result" || b.kind === "worker_assign",
          )}
        />
      </div>
    </div>
  ) : m.role === "user" && m.blocks.every(isIndependentEvent) && m.blocks.length > 0 ? (
    <div key={rowKey} {...findAnchor} className="mx-auto flex w-full max-w-[85%] flex-col gap-2">
      <IndependentEvents blocks={m.blocks} />
    </div>
  ) : m.role === "user" &&
    m.blocks.some(
      (b) =>
        b.kind === "subagent_result" ||
        b.kind === "subagent_brief" ||
        b.kind === "worker_result" ||
        b.kind === "worker_assign",
    ) ? (
    // runtime 注入的子代理结果（契约 3）与子会话首条任务简报
    // （<ginno_subagent_brief>）在历史重放中是 HumanMessage，重载后以
    // user 角色回来：折成卡片系统行渲染，而不是落到 UserBlocks
    // （它不认识这些块，会渲染成空气泡）。混合 worker 回传的旧记录也走这里。
    <div key={rowKey} {...findAnchor} className="flex flex-col items-center gap-2">
      <div className="flex w-full max-w-[85%] flex-col gap-2">
        <IndependentEvents blocks={m.blocks} />
        <SubagentBlocks
          sourceBlocks={m.blocks}
          session={subagent}
          blocks={m.blocks.filter(
            (
              b,
            ): b is Extract<
              Block,
              | { kind: "subagent_result" }
              | { kind: "subagent_brief" }
              | { kind: "worker_result" }
              | { kind: "worker_assign" }
            > =>
              b.kind === "subagent_result" ||
              b.kind === "subagent_brief" ||
              b.kind === "worker_result" ||
              b.kind === "worker_assign",
          )}
        />
      </div>
    </div>
  ) : m.role === "user" && m.blocks.some((b) => b.kind === "steer") ? (
    // A steered message with no assistant step to attach to (absorbed
    // by the turn's first model request, or the transcript ended on
    // it): a full-width band, not a right-aligned bubble — it is not a
    // turn of its own (design §4.2).
    <div key={rowKey} {...findAnchor} className="flex flex-col gap-1">
      {m.blocks
        .map((b, index) => b.kind === "steer" && (
          <div key={b.steerId ?? index} data-block-idx={index}><SteerBand block={b} sessionId={sessionId} /></div>
        ))}
    </div>
  ) : m.role === "user" &&
    m.blocks.some((b) => b.kind === "text" && b.text.trimStart().startsWith("[lastwords]")) ? (
    // 遗言信封（2026-11-19）：机器注入的 [lastwords] 文本——全宽系统卡，
    // 不落右对齐用户气泡（见 blocks.LastwordsCard 注释）。
    <div key={rowKey} {...findAnchor} className="flex flex-col items-center gap-2">
      <div className="flex w-full justify-center">
        <LastwordsCard
          text={
            m.blocks.find(
              (b): b is Extract<Block, { kind: "text" }> =>
                b.kind === "text" && b.text.trimStart().startsWith("[lastwords]"),
            )?.text ?? ""
          }
        />
      </div>
      <TurnIdChip turnId={m.turnId} />
    </div>
  ) : m.role === "user" ? (
    <div key={rowKey} {...findAnchor} className="group/delegated-message flex flex-col items-end gap-1">
      <MessageActions blocks={actionMessage.blocks} turnId={m.turnId} remember={rememberActions()} />
      {/* w-full (not max-w-full): the row width must be definite so the
          bubble's max-w-[78%] resolves against the column, not against
          the row's own shrink-to-fit width — otherwise the percentage
          collapses the bubble and the text overflows to the right. */}
      <div className="group flex w-full items-center justify-end gap-2">
        {m.status === "failed" && (
          <div className="flex shrink-0 items-center gap-1.5">
            {retryable && (
              <>
                <button
                  onClick={() => editResend(m.id)}
                  className="rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted opacity-0 transition-opacity hover:text-txt group-hover:opacity-100"
                >
                  {tc("sendFailed.editResend")}
                </button>
                <button
                  onClick={() => dismissFailed(m.id)}
                  className="rounded-md border border-line2 px-1.5 py-0.5 text-[10px] text-muted opacity-0 transition-opacity hover:text-red group-hover:opacity-100"
                >
                  {tc("sendFailed.delete")}
                </button>
              </>
            )}
            {retryable && !unconfirmed ? (
              <button
                onClick={() => retryFailed(m.id)}
                title={tc("sendFailed.titleRetry", { reason: failText(m.failReason) })}
                aria-label={tc("sendFailed.ariaRetry")}
                className="shrink-0 transition-transform hover:scale-110"
              >
                <AlertCircle className="h-[18px] w-[18px] text-red" />
              </button>
            ) : (
              <span title={unconfirmed ? tc("sendFailed.unconfirmed") : tc("sendFailed.title", { reason: failText(m.failReason) })}>
                <AlertCircle className="h-[18px] w-[18px] shrink-0 text-red/50" />
              </span>
            )}
          </div>
        )}
        {m.status === "sending" && (
          <Loader2 className="h-4 w-4 shrink-0 animate-spin text-faint" aria-label={tc("composer.sendingAria")} />
        )}
        <div
          data-message-bubble="user"
          className={`max-w-[78%] rounded-xl rounded-tr-md border px-3.5 py-2 text-sm leading-relaxed ${
            m.status === "failed"
              ? "border-red/40 bg-card2/60 text-muted"
              : "border-line bg-card2 text-txt"
          }`}
        >
          <UserBlocks blocks={m.blocks} sessionId={sessionId} />
        </div>
      </div>
      {delegationActions && <DelegatedMessageActions {...delegationActions} message={actionMessage} align="right" />}
      {m.status === "failed" && (
        <div className="selectable text-[10px] text-red/80">
          {unconfirmed ? tc("sendFailed.unconfirmed") : <>
            {tc("sendFailed.label")}{m.failReason ? `: ${failText(m.failReason)}` : ""}
            {retryable && tc("sendFailed.retryHint")}
          </>}
        </div>
      )}
      {/* AgentTeam 投递回执 sysline（backlog P1-1）。三态语义严格区分：
          stalled **也已发送**，只给「进入工作台」不给重发（重发=重复投递）；
          blocked 原子拒绝一个字都没发，引导去代答而不是重发。 */}
      {(m.teamDeliveries ?? (m.teamDelivery ? [m.teamDelivery] : [])).map((delivery, index) => (
        <div
          key={index}
          className={`selectable flex items-center gap-1.5 text-[10px] ${
            delivery.receipt === "failed"
              ? "text-red/80"
              : delivery.receipt === "stalled"
                ? "text-yellow/90"
                : "text-faint"
          }`}
        >
          <span>
            {delivery.receipt === "delivered"
              ? tc("team.receiptDelivered", {
                  name: delivery.displayName || "",
                  channel: delivery.channel === "queue"
                    ? tc("team.receiptQueued")
                    : delivery.channel === "steer"
                      ? tc("team.receiptSteer")
                      : "",
                })
              : delivery.receipt === "stalled"
                ? tc(delivery.reason === "unconfirmed" ? "team.receiptUnknown" : "team.receiptStalled", { name: delivery.displayName || "" })
                : delivery.reason === "agent_blocked"
                  ? tc("team.receiptBlocked", { name: delivery.displayName || "" })
                  : tc("team.receiptFailed", {
                      name: delivery.displayName || "",
                      reason: delivery.error || delivery.reason || "",
                    })}
          </span>
          {/* blocked / stalled 都给「进入工作台」——去处理卡点或看进度，
              而不是重发。failed 的其他原因走上面的通用重试入口。 */}
          {(delivery.receipt === "stalled"
            || delivery.reason === "agent_blocked")
            && delivery.memberSessionId && (
            <button
              onClick={() => {
                const d = delivery;
                // 与回帖卡同一范式（P2-25）：不在 /team 先存一次性意图
                // 再导航，否则纯 window 事件只有 /team 在监听会静默丢失。
                if (window.location.pathname !== "/team") {
                  stashOpenMemberIntent({
                    teamId: d.teamId,
                    instanceId: d.instanceId || "",
                    sessionId: d.memberSessionId || "",
                  });
                  router.push("/team");
                }
                requestOpenMemberWorkspace(
                  d.memberSessionId || "", d.instanceId || "", d.teamId,
                );
              }}
              className="rounded border border-line2 px-1.5 py-0.5 text-[10px] text-muted transition-colors hover:text-txt"
            >
              {tc("team.receiptOpenWorkspace")}
            </button>
          )}
        </div>
      ))}
    </div>
  ) : m.error ? (
    <div key={rowKey} {...findAnchor} className="min-w-0 rounded-xl">
      <ErrorCard
        message={m.blocks[0]?.kind === "text" ? m.blocks[0].text : ""}
        turnId={m.turnId}
        canRetry={!!m.sendPayload && retryable}
        busy={running}
        onRetry={() => retryError(m.id)}
        onRetryFromCheckpoint={() => retryFromCheckpoint(m.id)}
      />
    </div>
  ) : (
    <>
      {handoff && (
        <HandoffDivider agent={agent} agentName={m.agentName} />
      )}
      <div {...findAnchor} className="group/delegated-message min-w-0 rounded-xl">
      {m.teamReply ? (
        // AgentTeam 成员回帖（§5.2 要点 2）：渲染成回帖卡而非普通气泡。
        <TeamReplyCard meta={m.teamReply} agentId={m.agentId} blocks={m.blocks} />
      ) : (
      <>
      {(echo || notice) && (
        <details data-find-row={echoKey ?? noticeKey} data-msg-id={echo?.id ?? notice?.id} tabIndex={-1}
          className="mt-2 text-xs text-muted">
          <summary className="cursor-pointer">{tc("lastwords.details")}</summary>
          {notice && <div data-find-row={echo ? noticeKey : undefined} data-msg-id={echo ? notice.id : undefined} tabIndex={-1}>
            {notice.blocks.map(b => b.kind === "task_event" ? b.title : "").join("")}
          </div>}
          {echo && <LastwordsCard text={echo.blocks.map((b) => b.kind === "text" ? b.text : "").join("")} />}
        </details>
      )}
      <AssistantBubble key={sessionId}
        grouped={joined}
        remember={rememberActions()}
        resumed={resumed}
        agent={agent}
        agentName={m.agentName}
        subagentTypeName={
          subagent
            ? (subagent.subagent as { agent_type?: string } | undefined)?.agent_type
            : undefined
        }
        blocks={bubbleBlocks}
        streaming={m.id === liveId}
        compacting={compacting}
        connState={wsStatus ?? null}
        parkedTurn={parked}
        turnId={m.turnId}
        failed={m.failed}
        ts={m.ts}
        isTail={isTail}
        isLatestTurn={isTail}
        sessionKey={sessionId ?? null}
        onFileLink={onFileLink}
        onInspectProcess={onInspectProcess}
        onAnswerQuestion={onAnswer}
        // questionLive: is this session's turn actually alive? A
        // parked question keeps the server turn running WITHOUT a
        // message.end, so two signals cover it: `liveId` (this client
        // is watching the stream) and `serverRunning` (the answer to
        // the turn_state probe, which is the ONLY one that survives a
        // full reload — history rebuilds the card as pending, and
        // without the probe it would render disabled even though the
        // backend would accept the answer).
        // Deliberately not `running`: its questionPending term comes
        // from the card itself (circular — a stale pending card would
        // keep itself interactive forever).
        // 渠道会话（钉钉/企微）整体只读：提问在 IM 侧作答（tap 文本化），
        // 桌面卡片只展示——不给答题入口，避免两边抢答同一停车。
        questionLive={questionLive}
      />
      </>
      )}
      {m.id !== liveId && delegationActions && <DelegatedMessageActions {...delegationActions} message={m} />}
      </div>
    </>
  );
});
