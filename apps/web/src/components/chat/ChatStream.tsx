"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ComputerAccess, ComputerAccessLink } from "./stream/ComputerAccess";
import { BrowserAccess, BrowserAccessLink } from "./stream/BrowserAccess";
import { X, Check } from "lucide-react";
import { useGinno } from "@/lib/store";
import { useRouter } from "next/navigation";
import { useSteerQueue } from "@/lib/steerQueue";
import { chatSkillScope } from "@/lib/chatSkillScope";
import { loadToolLabels } from "@/lib/toolLabels";
import * as api from "@/lib/runtime";
import type { LinkedMentionEntry } from "@/components/chat/commandMenu";
import { isRemoteSession, isSyncReadonly } from "@/components/chat/remoteGuard";
import { MAX_SEND_TEXT_BYTES, textByteLength } from "@/lib/limits";
import { useTranslations } from "next-intl";
import { hasPendingTool, type Block } from "@/components/chat/blocks";
import type { SessionCompaction } from "./compactionState";
import { CompactionProgress } from "./stream/CompactionProgress";
import { SummarizeModal } from "./SummarizeModal";
import { ConfirmModal } from "@/components/ConfirmModal";
import {
  mentionDisplayMap,
  mentionDisplayToken,
  type MenuItem,
  type ResolvedMention,
  type Trigger,
} from "@/components/chat/commandMenu";
import type { WorkflowRun } from "@/lib/types";
import type { ContextState, SessionMeta, SessionUsage } from "@/lib/types";
import {
  mid,
  newTurnId,
  type Attachment,
  type ChatMsg,
  type FileAttachment,
  type PermissionPrompt,
  type SendPayload,
  type VersionPropose,
} from "./streamCore";
import { CHAT_COL } from "./columnWidth";
import { ProposeCard, SubagentTopBar } from "./streamCards";
import { SessionProgress } from "./SessionProgress";
import type { SessionWorkTarget } from "./sessionWork";
import { useChatStreamEngine, HOME_SLOT, draftSlotOf, isDraftSlot } from "./useChatStreamEngine";
import { resolveDraftAgentId } from "@/lib/draftTarget";
import { HISTORY_LOADING, type HistoryLoadStatus } from "./engine/history";
import { useComposerFiles } from "./useComposerFiles";
import { createAttemptSend } from "./stream/attemptSend";
import { useRunActions } from "./useRunActions";
import { useModelPick } from "./useModelPick";
import { useSummarizeFlow } from "./useSummarizeFlow";
import { ModAskCard, type ModAskState } from "./mod/ModAskCard";
import type { ModBandGroup } from "./mod/ModBand";
import { DelegationStatusBar } from "./stream/DelegationStatusBar";
import { isContextOnlyRow } from "./stream/contextRows";
import { useSessionFind } from "./stream/useSessionFind";
import { FindBar } from "./stream/FindBar";
import { ChannelStatusBar } from "./stream/ChannelStatusBar";
import { ModelChipMenu } from "./stream/ModelChipMenu";
import { PermissionPromptCard } from "./stream/PermissionPromptCard";
import { GoalBlockedCard } from "./stream/GoalBlockedCard";
import { TranscriptList, useTranscriptProjection } from "./stream/TranscriptList";
import { Composer } from "./stream/Composer";
import { BtwDock } from "./stream/BtwDock";
import { AgentChips } from "./stream/AgentChips";
import { parsePeerTarget } from "./stream/peerTarget";
import { HomeView } from "./stream/HomeView";
import AgentHome from "@/components/settings/agents/AgentHome";
import { useComposerResize } from "./stream/useComposerResize";
import { useComposerSend } from "./stream/useComposerSend";
import { useSuggestions } from "./stream/useSuggestions";
import { useFirstRun } from "./stream/useFirstRun";
import { useChatEventBridge } from "./stream/useChatEventBridge";
import { useLinkedMembersSync } from "./stream/useLinkedMembers";
import { useCompactionContextReload } from "./stream/useCompactionContextReload";
import { createComposerMenu } from "./stream/composerMenu";
import { createDistillActions } from "./stream/distillActions";
import { ChatTranscriptPanel } from "./stream/ChatTranscriptPanel";
import { canReplaceMissingSession, createSessionMissingHandler, type PendingComposerSend } from "./stream/sessionMissing";
import { useTranscriptViewport } from "./stream/useTranscriptViewport";
import { SessionAppPanel } from "./mcpApps/SessionAppPanel";
import { HideAppInput, useAppComposer } from "./mcpApps/AppComposer";
import appStyles from "./mcpApps/AppComposer.module.css";
import { AppTurnLine } from "./mcpApps/AppTurnLine";
import { DockedQuestionId } from "./AskUserCard";
import type { QuestionDrafts } from "./stream/questionDraft";
import type { QuestionBlock as PendingQuestion } from "./blocks/types";
import { AppReference } from "./mcpApps/SessionAppTabs";
import { isLocalDiagram } from "./mcpApps/workspace";
import { pageReference } from "./mcpApps/pageReference";
import { useMcpAppPreview, useMcpAppTranscript } from "./mcpApps/McpAppPreviewContext";
import { SessionSuggestions } from "./SessionSuggestions";
import { recapFeedback, SessionRecapCard } from "./SessionRecapCard";
import { useSessionRecap } from "./useSessionRecap";
import { createPortal } from "react-dom";
import { SessionActions } from "./SessionActions";
import { DistillMenu } from "./DistillMenu";
import { DelegatedGuideDialog, type SessionGuidance } from "./delegated/DelegatedGuideDialog";
import { DelegatedQuoteChips } from "./delegated/DelegatedQuoteChips";
import type { useDelegatedWorkspace } from "./delegated/useDelegatedWorkspace";

const EMPTY_TRANSCRIPT: ChatMsg[] = [];

export function ChatStream({
  session,
  sessionApps,
  actionsHost,
  sessionUsage,
  onUsageChange,
  onContextChange,
  onOpenGoal,
  delegated,
  onSocketLive,
  onOpenSessionWork,
  homeCover,
  inputLockedReason,
  plazaTeam,
}: {
  session: SessionMeta | null;
  sessionApps?: boolean;
  actionsHost?: HTMLDivElement | null;
  sessionUsage?: SessionUsage | null;
  onUsageChange?: (u: SessionUsage) => void;
  onContextChange?: (c: ContextState) => void;
  onOpenGoal?: () => void;
  delegated?: ReturnType<typeof useDelegatedWorkspace>;
  onSocketLive?: (live: boolean) => void;
  onOpenSessionWork?: (target: SessionWorkTarget, trigger: HTMLButtonElement) => void;
  homeCover?: React.ReactNode;
  /** 外部硬锁 Composer（团队空间停止 / 暂停）：见 stream/Composer 的 inputLockedReason。 */
  inputLockedReason?: string;
  plazaTeam?: import("@/lib/types").Team;
}) {
  const g = useGinno();
  const router = useRouter();
  // chat 域翻译；tr 为动态 key（failReason 稳定 key、状态枚举等）收敛后的
  // string 签名版本，存在性用 has 前置校验（理由见 blocks.tsx useChatT）。
  const tc = useTranslations("chat");
  const [transcript, setTranscriptSnapshot] = useState<{
    sid: string | null; rows: ChatMsg[]; history: HistoryLoadStatus;
  }>({ sid: null, rows: EMPTY_TRANSCRIPT, history: HISTORY_LOADING });
  const setTranscript = useCallback((sid: string | null, rows: ChatMsg[], history: HistoryLoadStatus) => {
    setTranscriptSnapshot((previous) =>
      previous.sid === sid && previous.rows === rows && previous.history === history
        ? previous
        : { sid, rows, history },
    );
  }, []);
  const [liveId, setLiveId] = useState<string | null>(null);
  // @session/@result 候选（LinkedSessionsChip 同款投影，mention 菜单数据源）：
  // 会话切换拉一次 + 30s 静默刷新（菜单打字路径只读 state，绝不发请求）。
  const [linkedMembers, setLinkedMembers] = useState<LinkedMentionEntry[]>([]);
  const [streamAgent, setStreamAgent] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const pendingComposerSend = useRef<PendingComposerSend | null>(null);
  const replacingSessions = useRef(new Set<string>());

  // Engine snapshots can replace the transcript on any frame or history fetch.
  // Keep dismissals per session and address the block in the unfiltered row.
  const [dismissedBySession, setDismissedBySession] = useState(
    () => new Map<string, ReadonlyMap<string, ReadonlySet<number>>>(),
  );
  const sessionId = session?.id;
  const currentTranscript = transcript.sid === sessionId ? transcript : null;
  const sourceMessages = currentTranscript?.rows ?? EMPTY_TRANSCRIPT;
  const historyStatus = currentTranscript?.history ?? HISTORY_LOADING;
  const dismissed = sessionId ? dismissedBySession.get(sessionId) : undefined;
  const visibleMessages = useCallback((rows: ChatMsg[]) => {
    const visible: ChatMsg[] = [];
    for (const message of rows) {
      // Pure context announcements become transient notices; they no longer
      // occupy a fixed row in the transcript or its search index.
      if (isContextOnlyRow(message)) continue;
      const indexes = message.role === "system" ? dismissed?.get(message.id) : undefined;
      if (!indexes) {
        visible.push(message);
        continue;
      }
      const blocks = message.blocks.filter((block, index) => block.kind !== "context" || !indexes.has(index));
      if (blocks.length) visible.push({ ...message, blocks });
    }
    return visible;
  }, [dismissed]);
  const messages = useMemo(() => visibleMessages(sourceMessages), [visibleMessages, sourceMessages]);
  const appActivity = useMcpAppTranscript(sessionId, sourceMessages);
  const dismissContextChip = useCallback(
    (msgId: string, block: Extract<Block, { kind: "context" }>) => {
      const row = sourceMessages.find((m) => m.role === "system" && m.id === msgId);
      const index = row?.blocks.indexOf(block) ?? -1;
      if (!sessionId || index < 0) return;
      setDismissedBySession((previous) => {
        const sessionDismissals = new Map(previous.get(sessionId));
        sessionDismissals.set(msgId, new Set(sessionDismissals.get(msgId)).add(index));
        return new Map(previous).set(sessionId, sessionDismissals);
      });
    },
    [sessionId, sourceMessages],
  );

  useLinkedMembersSync(session?.id, setLinkedMembers);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [fileAttachments, setFileAttachments] = useState<FileAttachment[]>([]);
  const [dragOver, setDragOver] = useState(false);
  const [target, setTarget] = useState<string | null>(null);
  // 技能清单随「当前对话作用域」刷新（P05）：会话 / @角色 / 项目变化即重新拉取，
  // 斜杠菜单与搜索只见该角色在该会话里可用的技能；新建草稿按 @的角色解析。
  // 刷新键用作用域键而非对象，避免每次渲染重复请求。
  const skillScope = useMemo(
    () => chatSkillScope(session, target),
    // 只跟身份键走：session 对象每次 patch 都是新引用，按引用依赖会每条消息重拉清单。
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [session?.id, session?.agent_id, session?.project_slug, target],
  );
  useEffect(() => {
    void g.reloadSkills(skillScope);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [skillScope]);
  const [permission, setPermission] = useState<PermissionPrompt | null>(null);
  const [propose, setPropose] = useState<VersionPropose | null>(null);
  // Last `turn.state` probe answer: the server says a turn runs/parks for
  // this session. The non-circular liveness source for question cards rebuilt
  // from history — after a full reload liveId is null, yet a parked ask_user
  // still accepts answers (backend resumes them from ANY socket).
  const [serverRunning, setServerRunning] = useState(false);
  const [compactionState, setCompaction] = useState<SessionCompaction | null>(null);
  const compaction = compactionState?.sessionId === session?.id ? compactionState?.activity : undefined;
  const compacting = !!compaction;
  // 压缩结束（自动压缩 / 手动 /compact 都会发 context.compacting done）后：
  // 圆环与压缩建议卡此前要等下一轮 usage 帧或切会话才更新，压缩完还挂着
  // 「接近压缩阈值」。这里立刻按持久用量重取上下文口径并让建议重拉一次。
  const [contextReload, setContextReload] = useState(0);
  const wasCompactingRef = useRef(false);
  useCompactionContextReload({
    compacting, sessionId: session?.id, onContextChange, setContextReload, wasCompactingRef,
  });
  const [wsStatus, setWsStatus] = useState<"connecting" | "live" | "reconnecting" | "offline">("connecting");
  // Command/mention autocomplete: open menu (items + active index + trigger).
  const [menu, setMenu] = useState<{ items: MenuItem[]; active: number; trigger: Trigger } | null>(null);
  // Mid-turn steering queue (docs/steering-design.md). Shared with the floating
  // quick-chat window; the hook owns the queue + acks, this component renders
  // it. `steerItems` (below) is read during render.
  const steerQ = useSteerQueue();
  // Visible feedback for a send blocked by an in-flight attachment (image
  // compression / document upload). Both paths used to return silently — the
  // user pressed send and NOTHING happened. Auto-clears after a few seconds.
  const [composerHint, setComposerHint] = useState<string | null>(null);
  const delegatedClient = delegated?.surface.client;
  const [guidance, setGuidance] = useState<{ client: NonNullable<typeof delegatedClient>; selection: SessionGuidance }>();
  const guidanceTarget = guidance?.client === delegatedClient ? guidance?.selection : undefined;
  useEffect(() => {
    if (guidance && !guidanceTarget) setGuidance(undefined);
  }, [guidance, guidanceTarget]);
  useEffect(() => { onSocketLive?.(wsStatus === "live"); }, [onSocketLive, wsStatus]);
  const unread = !!session?.unread || (!!sessionId && g.unreadSessions[sessionId] !== undefined);
  const {
    scrollRef, innerRef, stickRef, resetTranscriptWindowRef, hasLater, showJumpLatest,
    onWindowEndChange, noteScrollInput, trackScrollPosition, pinToBottom, jumpToLatest: jumpViewportToLatest,
  } = useTranscriptViewport({ messages, sessionId, unread });
  // Cmd+F 会话内搜索（session-find-bar-design）：索引=数据层全量，
  // 高亮=Highlight API painter，跳转复用转录的行键定位。
  const projection = useTranscriptProjection(messages, session?.id);

  const transcriptTouchY = useRef<number | null>(null);
  const transcriptScrollInputRef = useRef<((forward?: boolean, home?: boolean) => void) | null>(null);
  function handleTranscriptScrollInput(el: HTMLDivElement, forward: boolean) {
    noteScrollInput(el, forward);
    transcriptScrollInputRef.current?.(forward);
  }
  const fileRef = useRef<HTMLInputElement | null>(null);
  const composerBoxRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  // connectRef: the reconnect button always calls this; updated on each session switch
  const connectRef = useRef<() => void>(() => {});
  const [runs, setRuns]   = useState<WorkflowRun[]>([]);
  // Run id pending delete confirmation (ConfirmModal guards the destructive op).
  const [confirmDelRun, setConfirmDelRun] = useState<string | null>(null);
  const sumPendingRef = useRef<string | null>(null);
  // Receipt shown briefly after a version_propose decision (card already unmounted).
  const [proposeResult, setProposeResult] = useState<
    { decision: "allow" | "deny"; workflowId: string; fromVersion: number } | null
  >(null);
  // Claude Code Mods band 插槽(claude-code-mods-design.md §7.1):按 sid 存的
  // band 分段数组(每 mod 一段),composer 上方渲染。会话内瞬态,本地 state
  // 即可,不进全局 store。
  const [modBands, setModBands] = useState<Record<string, ModBandGroup[]>>({});
  // $.ui.ask(§7.3):按 sid 存的待答问题,浮层渲染(见文件尾部 ModAskCard)。
  const [modAsks, setModAsks] = useState<Record<string, ModAskState | null>>({});
  // 「沉淀为…」 request in flight.
  const [distillBusy, setDistillBusy] = useState(false);

  // Composer 高度：undefined = 自适应（有上限）；数字 = 用户拖拽后的固定高度。
  const { composerH, setComposerH, onResizeStart } = useComposerResize({ composerBoxRef });

  // 文件/图片挂载管线（useComposerFiles）与 engine 互相依赖：engine 的 deps
  // 要 uploadOneDoc/attachOne，而它们要读 engine 的共享 ref。经 holder 打破环
  // ——engine 调用后立即填充，函数体只在调用期读取（见 useComposerFiles 注释）。
  const composerRefsHolder = useRef<{
    curSessionIdRef: { current: string | null };
    draftCacheRef: {
      current: Record<
        string,
        { input: string; attachments: Attachment[]; files?: FileAttachment[]; mentions?: ResolvedMention[] }
      >;
    };
    pendingDocsRef: { current: Array<{ file: File; tmpId: string }> };
    pendingPathsRef: { current: Array<{ path: string; tmpId: string }> };
  } | null>(null);
  const {
    imagesReading, addFiles, attachPaths, uploadOneDoc, attachOne,
  } = useComposerFiles({
    g, session, setAttachments, setFileAttachments, refs: composerRefsHolder,
  });

  // attemptSend 实现见 ./stream/attemptSend.ts；实现体依赖引擎返回值，
  // 故用 hoisted 包装转发（与拆分前的函数声明同语义）。
  let attemptSendImpl: ReturnType<typeof createAttemptSend> | null = null;
  function attemptSend(sid: string, payload: SendPayload, userMsgId?: string, fromComposer = false) {
    return attemptSendImpl!(sid, payload, userMsgId, fromComposer);
  }

  const {
    activeSidRef, curSessionIdRef, storeRef, liveBySessionRef,
    socketsRef, permsRef, proposeRef, busyBySessionRef, compactionRef, streamAgentRef,
    seenTurnStartRef, ioSeqRef, sendSeqRef, draftCacheRef, mentionsRef,
    runsBySessionRef, pendingDocsRef, pendingPathsRef, missingSessionsRef,
    syncDisplay, connectSession, waitForSocketOpen,
    dropSteer, showComposerHint, enqueueSteer, recallSteers,
    respond, stopTurn, respondPropose, answerQuestion, decideSubagentPlan,
    retryFailed, editResend, dismissFailed, retryError, retryFromCheckpoint,
    sendModUiPress, sendModUiAnswer, sendBtw, cancelBtw,
    mapHistory, loadHistory, retryInitialHistory, retryTailHistory, hasOlderHistory, historyRevision, canConfirmReading,
  } = useChatStreamEngine({
    g, steerQ, session, onUsageChange, onContextChange, permission, propose,
    input, attachments, fileAttachments, target,
    setTranscript, setRuns, setLiveId, setWsStatus, setPermission, setPropose,
    setStreamAgent, setServerRunning, setCompaction, setInput, setAttachments, setTarget, setMenu,
    setFileAttachments, setComposerHint, setProposeResult, setModBands, setModAsks,
    connectRef, textareaRef, sumPendingRef,
    pinToBottom, uploadOneDoc, attachOne, attemptSend, onSessionMissing, recomputeMenu,
    finishSynthesisWait,
  });

  // attemptSend 实现（依赖与拆分前闭包同源），挂到上方 hoisted 包装。
  attemptSendImpl = createAttemptSend({
    tc,
    session,
    agentById: (id?: string | null) => g.agents.find((a) => a.id === id) ?? null,
    storeRef,
    liveBySessionRef,
    socketsRef,
    busyBySessionRef,
    compactionRef,
    streamAgentRef,
    seenTurnStartRef,
    ioSeqRef,
    sendSeqRef,
    missingSessionsRef,
    pendingComposerSend,
    replacingSessions,
    syncDisplay,
    showComposerHint,
    failSend,
    onSessionMissing,
    canReplaceMissingSession,
  });

  const sessionFind = useSessionFind({
    historyLoading: historyStatus.kind === "loading",
    messages, projection, sessionId, scrollRef, sourceMessages, liveId,
    visibleMessages, mapHistory, loadHistory, historyRevision,
  });
  composerRefsHolder.current = { curSessionIdRef, draftCacheRef, pendingDocsRef, pendingPathsRef };
  const focusComposer = delegated?.focusComposer;
  useEffect(() => {
    if (focusComposer) textareaRef.current?.focus({ preventScroll: true });
  }, [focusComposer]);
  const sumFlow = useSummarizeFlow({
    g, session, sumPendingRef, runsBySessionRef, syncDisplay,
  });
  const {
    summarize, sumBusy, sumErr, sumCreated, sumSource, freshSummarize, openSummarize,
    closeSummarize, createFromSummarize, openDevFromSummarize,
  } = sumFlow;
  // summarize hook 在 engine 之后调用，而 engine 的 synthesis.event 分支要
  // 触发它的 resolver：这里包一层提升声明的桥（运行时才调用，无 TDZ 问题）。
  function finishSynthesisWait(id: string) {
    return sumFlow.finishSynthesisWait(id);
  }

  // 「沉淀为…」入口实现见 ./stream/distillActions.ts。
  const { pickDistill, reportDistill } = createDistillActions({
    tc, router, session, distillBusy, setDistillBusy, openSummarize,
  });

  // 运行卡片操作（取消/暂停/继续/重试/删除）。
  const {
    cancelRun, pauseRun, continueRun, retryRun, retryRunFromCheckpoint, deleteRun,
  } = useRunActions({ g, curSessionIdRef, runsBySessionRef, syncDisplay });

  // 模型 chip：home 待生效模型/挂载目录 + 服务端热切。
  const modelPick = useModelPick({ g, session, target });
  const {
    homeModel, homeCreatingRef, pendingMounts, setPendingMounts, resetPendingMounts,
    modelOpen, setModelOpen, pickModel, enabledProviders,
    targetAgent, homeEffective, homeModelSource, modelChipLabel,
    thinkingEffort, pickModelAndThinking,
  } = modelPick;

  // 首页草稿的待挂载目录按人隔离（P03-05：从另一人名下新建不带原目录，返回
  // 后原目录仍在）：切槽时存回旧槽、从新槽恢复。与 useChatStreamEngine 的
  // 文本/附件草稿槽同一键。
  const draftSlot = session?.id ?? draftSlotOf(g.draftAgentId);
  const prevMountSlotRef = useRef<string | null>(null);
  useEffect(() => {
    const prev = prevMountSlotRef.current;
    if (prev && prev !== draftSlot) {
      const d = (draftCacheRef.current[prev] ??= { input: "", attachments: [] });
      d.mounts = pendingMounts;
    }
    prevMountSlotRef.current = draftSlot;
    if (isDraftSlot(draftSlot)) {
      setPendingMounts(draftCacheRef.current[draftSlot]?.mounts ?? { ids: [], primary: null });
    }
    // pendingMounts 故意不进依赖：只在槽切换时搬运，用户改目录不触发写回。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftSlot]);

  // V2 P2-3 首启引导（仅首页、且还没有任何会话）。
  const {
    showFirstRun, firstRunBusy, dismissFirstRun, firstRunAsk,
    firstRunWorkflow, firstRunMountFolder,
  } = useFirstRun({ g, session, textareaRef, homeModel, setPendingMounts });

  // 页面刷新后的 run 卡片水合（run view 方案）：runsBySessionRef 只由
  // run.bind 推送填充，刷新后历史绑定会丢。store 的 workflowRuns 是全量
  // 列表——在该会话的条目还「不存在」时播种一次（复制数组，绝不覆盖已有
  // 条目；之后的增量仍走 engine 里 run.bind / run.event 的原地变更路径）。
  // store 首次加载完成前不播种（空列表播种会把这个会话永久钉成无绑定）。
  useEffect(() => {
    const sid = session?.id;
    if (!sid || !g.workflowRuns.length) return;
    if (runsBySessionRef.current[sid] !== undefined) return;
    runsBySessionRef.current[sid] = g.workflowRuns.filter(
      (r) => r.present_in_session_id === sid,
    );

    syncDisplay(sid);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.id, g.workflowRuns]);


  // Pre-load tool display labels from settings (cached at module level).
  // 语言加载由根部 I18nProvider 负责（原 loadPromptLang 已移除）。
  useEffect(() => { loadToolLabels(); }, []);




  const running =
    liveId !== null || !!permission || !!propose || messages.some((m) => hasPendingTool(m.blocks));

  // Session recap card: cached read on session switch, manual /recap + entry
  // button, auto triggers (long turn end / reopening on a later day).
  const recap = useSessionRecap(session, messages, running, outcome => showComposerHint(recapFeedback(tc, outcome)));

  // V2 P2-1 execution-time suggestions（状态/加载/动作在 useSuggestions 内）。
  const { suggestBusy, visibleSuggestions, dismissSuggestion, runSuggestionAction } =
    useSuggestions({
      g, session, running, target, attemptSend, showComposerHint, setModelOpen, reportDistill,
      reloadKey: contextReload,
    });

  // Keep the interrupt in the transcript for replay. Its only live editor
  // sits in the composer, including when an app covers the transcript.
  const question = useMemo(() => {
    for (const message of messages) {
      const pending = message.blocks.find((b): b is PendingQuestion => b.kind === "question" && b.status === "pending");
      if (pending) return pending;
    }
  }, [messages]);
  const parked = !!permission || !!propose || !!question;
  const clearBrowserWait = useCallback((sid: string, waitId: string) => {
    if (permsRef.current[sid]?.cuaWaitId !== waitId) return;
    permsRef.current[sid] = null;
    setPermission(current => current?.cuaWaitId === waitId ? null : current);
  }, [permsRef]);
  const preview = useMcpAppPreview();
  const currentApp = sessionApps && preview?.sessionId === sessionId ? preview?.active : undefined;
  const attachApp = !!currentApp && !parked && !plazaTeam && !session?.channel && session?.type !== "delegation";

  const draftSession = sessionApps && preview?.sessionId === sessionId ? preview?.draftSession : undefined;
  const dirty = !!(input.trim() || attachments.length || fileAttachments.length || imagesReading);
  useEffect(() => {
    if (!draftSession || !sessionId || !dirty) return;
    draftSession.current = sessionId;
    return () => { draftSession.current = null; };
  }, [draftSession, sessionId, dirty]);
  const diagram = attachApp && !preview?.workspace.detached && isLocalDiagram(currentApp.target) ? preview?.copy : undefined;

  // The displayed session's queued steer entries, read live from the shared hook
  // (it re-renders this component whenever the queue changes).
  const steerItems = session ? steerQ.itemsFor(session.id) : [];

  // Composer 发送管线（输入历史 / parked 分派 / steering 排队 / 首页懒建）。
  const { send, historyFor, inputHistoryRef, creating: homeCreating, runRecapStep } = useComposerSend({
    diagram,
    pageRef: attachApp && !preview?.workspace.detached ? pageReference(currentApp.target, currentApp) : undefined,
    g, session, delegatedQuotes: delegated?.quotes, clearDelegatedQuotes: delegated?.clearQuotes, input, setInput, attachments, setAttachments,
    fileAttachments, setFileAttachments, target, setTarget, setMenu,
    parked, permission, propose, imagesReading, showComposerHint, attemptSend,
    isReplacingSession: (sid) => replacingSessions.current.has(sid),
    pendingModelSave: modelPick.pendingModelSave,
    onSubmit: (fromRecap) => {
      if (fromRecap) recap.collapse();
      if (!currentApp) jumpToLatest();
    },
    trackAppTurn: currentApp ? preview?.trackTurn : undefined,
    storeRef, busyBySessionRef, mentionsRef, enqueueSteer, steerQ, respond, respondPropose,
    homeCreatingRef, homeModel, pendingMounts, resetPendingMounts,
    curSessionIdRef, connectSession, pendingDocsRef, pendingPathsRef,
    uploadOneDoc, attachOne, waitForSocketOpen,
    compactionRef, draftCacheRef,
    onRecap: recap.generateManual,
  });

  // Session goal (goal-design.md) — drives the stop=pause button and the
  // paused/blocked resume banner.
  const goal = session ? g.goalBySession[session.id] ?? null : null;
  const goalActive = goal?.status === "active";
  const goalCanResume = goal?.status === "paused" || goal?.status === "usage_limited";
  // Dismiss the resume banner per mount; reappears when the session is reopened.
  const [resumeDismissed, setResumeDismissed] = useState(false);
  useEffect(() => {
    setResumeDismissed(false);
  }, [session?.id, goal?.status]);

  function jumpToLatest() {
    sessionFind.close();
    jumpViewportToLatest();
  }

  useChatEventBridge({
    curSessionIdRef, draftCacheRef, mentionsRef,
    busyBySessionRef, textareaRef, session, input, setInput, jumpToLatest,
    enqueueSteer, attemptSend,
    composerInsert: g.composerInsert, clearComposerInsert: g.clearComposerInsert,
    recomputeMenu,
  });

  // 实现见 ./stream/sessionMissing.ts；同名 hoisted 声明转发（createAttemptSend
  // 的 deps 在上面已引用 failSend，engine deps 引用了 onSessionMissing）。
  let sessionMissingImpl: ReturnType<typeof createSessionMissingHandler> | null = null;
  function onSessionMissing(sid: string, socket?: WebSocket, turnId?: string): boolean {
    return sessionMissingImpl!.onSessionMissing(sid, socket, turnId);
  }
  function failSend(sid: string, uid: string, reason: string) {
    sessionMissingImpl!.failSend(sid, uid, reason);
  }
  sessionMissingImpl = createSessionMissingHandler({
    g, tc, session, storeRef, liveBySessionRef, busyBySessionRef, syncDisplay,
    replacingSessions, pendingComposerSend, connectSession, waitForSocketOpen, attemptSend,
  });

  const agentById = (id?: string | null) => g.agents.find((a) => a.id === id) ?? null;

  const isHome = !session;

  // ─── Command / mention autocomplete ────────────────────────────────────────
  // 实现见 ./stream/composerMenu.ts；这里保留同名 hoisted 声明转发（engine 的
  // deps 在上面已引用 recomputeMenu，与拆分前 function 声明提升同语义）。
  let composerMenuImpl: ReturnType<typeof createComposerMenu> | null = null;
  function recomputeMenu(text: string) {
    composerMenuImpl!.recomputeMenu(text);
  }
  // Insert the picked item, record its resolved mention, and refocus the caret
  // right after the inserted token (ready to type the prompt).
  function pickItem(item: MenuItem) {
    composerMenuImpl!.pickItem(item);
  }
  composerMenuImpl = createComposerMenu({
    g, session, plazaTeam, linkedMembers, menu, input, setInput, setMenu, textareaRef, mentionsRef, setTarget,
  });

  // Composer box extracted so the landing home can center it. Same single
  // instance; the two keyed slots force a clean remount on home↔session
  // transitions (all composer state lives on ChatStream — only DOM focus is
  // lost, and home autofocuses above).
  const hideDel = session?.type === "delegation"; // 回放会话隐藏 goal 条等会话级控件
  // 渠道会话（钉钉/企微，type="channel"）：对话在 IM 侧，桌面只读；agent/
  // 模型/挂载 chips 保留（ChannelStatusBar 内嵌模型 chip）。
  const isChannel = session?.type === "channel";
  const localRoot = session && (!session.type || session.type === "main" || session.type === "quick")
    && !session.channel && !session.parent_session_id && !session.workflow_id && !isRemoteSession(session) && !isSyncReadonly(session);
  const questionDrafts = useRef<QuestionDrafts>(new Map());
  const docked = session && !isChannel && session.type !== "delegation" && !permission && !propose
    && question?.id && (liveId !== null || serverRunning) ? question : undefined;
  useEffect(() => {
    if (!sessionId) return;
    const saved = questionDrafts.current.get(sessionId);
    if (saved && sourceMessages.some(m => m.blocks.some(b => b.kind === "question" && b.id === saved.id
      && (!b.qid || !saved.qid || b.qid === saved.qid) && b.status !== "pending"))) {
      questionDrafts.current.delete(sessionId);
    }
  }, [sessionId, sourceMessages]);
  const appInput = useAppComposer(currentApp, textareaRef, {
    draft: !!(input || attachments.length || fileAttachments.length),
    reveal: !!(g.composerInsert || g.composerDragOver || composerHint || imagesReading),
    parked: parked || !!compaction || !!proposeResult || goal?.status === "blocked" || !!(attachments.length || fileAttachments.length || steerItems.length),
    running, stop: stopTurn,
  });
  const composerBoxEl = (
    <Composer
      appMode={!!currentApp}
      question={docked && session ? {
        sid: session.id, block: docked, drafts: questionDrafts.current,
        live: !compacting && !replacingSessions.current.has(session.id),
        onAnswer: (id, text, option, skip, qid) => {
          if (curSessionIdRef.current !== session.id || replacingSessions.current.has(session.id)) return false;
          // Only a fixed-choice single question can redirect the current turn.
          const redirect = !docked.multi && !docked.allowFreeText && !skip && option === null;
          const sent = redirect
            ? answerQuestion(id, "", null, true, qid, { text, agentId: session.agent_id ?? null })
            : answerQuestion(id, text, option, skip, qid);
          if (sent && !currentApp) jumpToLatest();
          return sent;
        },
      } : undefined}
      inputLockedReason={inputLockedReason}
      compacting={compacting}
      g={g}
      session={session}
      isHome={isHome}
      delegatedQuotes={delegated?.quotes.length ? <DelegatedQuoteChips quotes={delegated.quotes} remove={delegated.removeQuote} /> : undefined}
      running={running}
      parked={parked}
      wsStatus={wsStatus}
      onReconnect={() => connectRef.current()}
      composerHint={composerHint}
      imagesReading={imagesReading}
      steerItems={steerItems}
      dropSteer={dropSteer}
      recallSteers={recallSteers}
      composerBoxRef={composerBoxRef}
      textareaRef={textareaRef}
      fileRef={fileRef}
      composerH={composerH}
      setComposerH={setComposerH}
      onResizeStart={onResizeStart}
      dragOver={dragOver}
      setDragOver={setDragOver}
      addFiles={addFiles}
      input={input}
      setInput={setInput}
      attachments={attachments}
      setAttachments={setAttachments}
      fileAttachments={fileAttachments}
      setFileAttachments={setFileAttachments}
      menu={menu}
      setMenu={setMenu}
      pickItem={pickItem}
      recomputeMenu={recomputeMenu}
      mentionsRef={mentionsRef}
      historyFor={historyFor}
      inputHistoryRef={inputHistoryRef}
      homeCreating={homeCreating}
      referenceBlocked={diagram?.blocked}
      send={send}
      stopTurn={stopTurn}
      onRecap={recap.generateManual}
      recapBusy={recap.state.loading}
      sendBtw={(text) => {
        const sent = !!session && !!sendBtw(session.id, text);
        setComposerHint(sent ? null : tc("btw.sendFailed"));
        return sent;
      }}
      goalActive={goalActive}
      modBands={session ? modBands[session.id] : undefined}
      onModUiPress={sendModUiPress}
      model={modelPick}
    />
  );

  // 个人会话身份固定（agent 方案 P03-01）：会话内没有角色选择器——输入区只
  // 读展示绑定身份；@名称 只是文本。chips 只在首页出现，用于选择**新会话**的
  // 目标人（显式选择 > 入口指定 > 用户默认）。团队广场仍走成员投递。
  // 首页：显式暂选（含 peer:<slug>）优先，否则显示草稿目标人（入口/默认）的选中态。
  const chipsTarget = session
    ? session.agent_id ?? null
    : (target ?? resolveDraftAgentId({ target, draftAgentId: g.draftAgentId, agents: g.agents }));

  const agentChipsEl = (
    <AgentChips
      g={g}
      session={session}
      target={isChannel ? null : chipsTarget}
      input={input}
      onSelect={(id) => {
        if (!session) {
          // 首页：本次显式选择成为草稿目标（发送时 target > 入口指定 > 默认）。不改
          // draftAgentId / 草稿槽：chip 只换「这条草稿发给谁」，已输入的文本、附件、
          // 挂载仍是同一份（P01-01：手选身份随草稿在 ⌘N / 会话往返后保留）。按人
          // 隔离的草稿槽只由「从某人名下进入」（侧栏组名 / 首页「开始对话」）切换。
          setTarget(id);
          return;
        }
        // 会话内（含渠道会话）不提供换人：旧实现这里 PATCH 换绑，现已锁定。
      }}
      onDeliver={(agentId) => {
        // P1-20：广场 chip = 插入 @mention 投递，不换 persona。
        // 照 pickItem 的显示形态化范式：输入框插「🤖 名字」，协议 token
        // 经 mentionDisplayMap 在发送时还原，并登记结构化 mention。
        if (!session) return;
        const t = g.teams.find((x) => x.main_session_id === session.id);
        const row = (t?.member_rows ?? []).find((r) => r.agent_id === agentId);
        if (!row || row.status === "blocked") return;
        const label = row.display_name;
        const token = `@agent:${label} `;
        const display = mentionDisplayToken("agent", label);
        mentionDisplayMap.set(display, token);
        setInput((cur) => (cur.includes(display) ? cur : `${cur}${cur && !cur.endsWith(" ") ? " " : ""}${display}`));
        const sid = session.id;
        const rest = (mentionsRef.current[sid] ?? []).filter(
          (m) => !(m.kind === "agent" && m.id === agentId),
        );
        mentionsRef.current[sid] = [...rest, { kind: "agent", id: agentId, label }];
      }}
    />
  );

  const canUseActions = !docked && !currentApp && !delegated?.surface.target
    && session?.type !== "subagent" && !hideDel && !isChannel;

  // 渠道会话的模型 chip：Composer 被只读状态条替换后，chip 移入状态条
  // （热切语义不变——下一次 LLM 调用生效）。
  const channelModelChip = (
    <ModelChipMenu
      session={session}
      label={modelChipLabel}
      homeModelSource={homeModelSource}
      targetAgent={targetAgent}
      homeEffective={homeEffective}
      enabledProviders={enabledProviders}
      thinkingEffort={thinkingEffort}
      saving={modelPick.modelSaving}
      open={modelOpen}
      onToggle={() => setModelOpen((v) => !v)}
      onClose={() => setModelOpen(false)}
      onPick={(pid, m) => void pickModel(pid, m)}
      onPickModelEffort={(pid, m, e) => void pickModelAndThinking(pid, m, e)}
    />
  );

  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col" data-chat-session={session?.id}>
      {isHome ? (
        <HomeView
          cover={homeCover}
          agents={g.agents}
          target={target}
          agentChips={agentChipsEl}
          composer={composerBoxEl}
          showFirstRun={showFirstRun}
          firstRunBusy={firstRunBusy}
          onMountFolder={() => void firstRunMountFolder()}
          onAsk={firstRunAsk}
          onWorkflow={firstRunWorkflow}
          onDismiss={dismissFirstRun}
          onChipFill={(fill) => {
            setInput(fill);
            requestAnimationFrame(() => textareaRef.current?.focus());
          }}
          onOpenGoal={onOpenGoal}
          agentHome={
            g.agentHomeId && g.agents.some((a) => a.id === g.agentHomeId) ? (
              <AgentHome
                agentId={g.agentHomeId}
                onNew={() => {
                  // 开始对话 = 回到该人的草稿 composer（不换人、不建会话）
                  g.setDraftAgentId(g.agentHomeId);
                  g.closeAgentHome();
                  requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }));
                }}
                onQuickTask={(text) => {
                  // 快捷任务 = 预填可编辑草稿；仍是用户点发送才创建会话（P02）
                  g.setDraftAgentId(g.agentHomeId);
                  g.closeAgentHome();
                  setInput(text);
                  requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }));
                }}
              />
            ) : null
          }
        />
      ) : (
        <>
      {session.type === "subagent" && <SubagentTopBar session={session} />}
      {session.type !== "subagent" && onOpenSessionWork && (
        <SessionProgress key={`progress-${session.id}`} session={session} onOpen={onOpenSessionWork} />
      )}
      {actionsHost && createPortal(
        <SessionActions key={session.id} sessionId={session.id} usage={sessionUsage} busy={distillBusy}
          access={!!(canUseActions && localRoot)} onDistill={canUseActions ? pickDistill : undefined} />, actionsHost,
      )}
      {/* Team streams have no workspace header. */}
      {!sessionApps && canUseActions && (
        <div className={`${CHAT_COL} mb-1 flex shrink-0 flex-wrap justify-end`}>
          {localRoot && <ComputerAccessLink sid={session.id} />}
          {localRoot && <BrowserAccessLink sid={session.id} />}
          <DistillMenu busy={distillBusy} onPick={pickDistill} />
        </div>
      )}
      {!hideDel && goal && goalCanResume && !resumeDismissed && (
        <div className={`${CHAT_COL} mb-2 flex items-center gap-2 rounded-lg border border-line2 bg-card px-3 py-2 text-xs`}>
          <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: "#f97316" }} />
          <span className="selectable flex-1 text-muted">
            {tc("goal.stalledLabel", { status: goal.status })}:
            <span className="text-txt">{goal.objective}</span>
          </span>
          <button
            onClick={() => void g.setGoalStatus(session!.id, "active")}
            className="rounded-md bg-violet px-2 py-1 text-[11px] font-medium text-white hover:opacity-90"
          >
            {tc("goal.resume")}
          </button>
          <button
            onClick={() => setResumeDismissed(true)}
            aria-label={tc("goal.dismissAria")}
            className="rounded-md p-1 text-faint hover:text-txt"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
      {sessionApps && preview?.sessionId === sessionId && <SessionAppPanel input={appInput} />}
      <div className={`relative flex-1 flex-col ${currentApp ? "hidden" : "flex"} ${plazaTeam ? "min-h-32" : "min-h-0"}`}>
      <DockedQuestionId.Provider value={docked?.id}>
      <ChatTranscriptPanel
        sessionFind={sessionFind} scrollRef={scrollRef} innerRef={innerRef} stickRef={stickRef}
        resetTranscriptWindowRef={resetTranscriptWindowRef} transcriptScrollInputRef={transcriptScrollInputRef}
        trackScrollPosition={trackScrollPosition} handleTranscriptScrollInput={handleTranscriptScrollInput}
        transcriptTouchY={transcriptTouchY} noteScrollInput={noteScrollInput}
        unread={unread}
        hasLater={hasLater} showJumpLatest={showJumpLatest} jumpToLatest={jumpToLatest}
        historyStatus={historyStatus} canConfirmReading={canConfirmReading} sessionId={sessionId} retryInitialHistory={retryInitialHistory} retryTailHistory={retryTailHistory}
        sourceMessages={sourceMessages} messages={messages} projection={projection} session={session}
        liveId={liveId} running={running} compacting={compacting} serverRunning={serverRunning}
        wsStatus={wsStatus} parked={parked} decideSubagentPlan={decideSubagentPlan}
        answerQuestion={answerQuestion} editResend={editResend} dismissFailed={dismissFailed}
        retryFailed={retryFailed} retryError={retryError} retryFromCheckpoint={retryFromCheckpoint}
        dismissContextChip={dismissContextChip} onWindowEndChange={onWindowEndChange}
        hasOlderHistory={hasOlderHistory} loadHistory={loadHistory} attemptSend={attemptSend}
        delegated={delegated} setGuidance={setGuidance} appActivity={appActivity} runs={runs}
        cancelRun={cancelRun} pauseRun={pauseRun} continueRun={continueRun} retryRun={retryRun}
        retryRunFromCheckpoint={retryRunFromCheckpoint} setConfirmDelRun={setConfirmDelRun}
      />
      </DockedQuestionId.Provider>
      </div>

      {confirmDelRun && (
        <ConfirmModal
          title={tc("confirmDeleteRun.title")}
          message={tc("confirmDeleteRun.message")}
          confirmLabel={tc("confirmDeleteRun.confirm")}
          onConfirm={() => {
            const id = confirmDelRun;
            setConfirmDelRun(null);
            deleteRun(id);
          }}
          onCancel={() => setConfirmDelRun(null)}
        />
      )}

      {localRoot && <ComputerAccess key={`computer-${session.id}`} sid={session.id} running={running} parked={parked} />}
      {localRoot && <BrowserAccess onResolved={clearBrowserWait} waitId={permission?.cuaWaitId} key={`browser-${session.id}-${permission?.cuaWaitId ?? ""}`} sid={session.id} running={running} parked={parked} hasDraft={!!input.trim()}
        draft={text => {
          setInput(current => current.trim() ? current : text);
          requestAnimationFrame(() => textareaRef.current?.focus());
        }} />}
      {permission && !permission.cuaWaitId && (
        <PermissionPromptCard permission={permission} onRespond={respond} />
      )}

      {propose && <ProposeCard propose={propose} onDecide={respondPropose} />}

      {proposeResult && (
        <div className={`${CHAT_COL} px-6`}>
          <div
            className={`anim-slide-in mb-2 flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs ${
              proposeResult.decision === "allow"
                ? "border-green/30 bg-green/[0.06] text-green"
                : "border-line bg-card2/40 text-muted"
            }`}
          >
            {proposeResult.decision === "allow" ? (
              <Check className="h-3 w-3" />
            ) : (
              <X className="h-3 w-3" />
            )}
            {proposeResult.decision === "allow"
              ? tc("propose.appliedReceipt", { id: proposeResult.workflowId, version: proposeResult.fromVersion })
              : tc("propose.rejectedReceipt", { id: proposeResult.workflowId })}
          </div>
        </div>
      )}

      {summarize && (
        <SummarizeModal
          dsl={summarize}
          busy={sumBusy}
          error={sumErr}
          createdName={sumCreated}
          sourceLabel={sumSource?.label}
          onClose={() => closeSummarize(!sumCreated)}
          onCreate={createFromSummarize}
          onRetry={sumSource?.id ? () => void freshSummarize(sumSource!.id) : undefined}
          onOpenDevSession={openDevFromSummarize}
        />
      )}

      {/* Keep decisions in normal flow and the same composer mounted across layout changes. */}
      <div data-app-composer={currentApp ? (appInput.hidden ? "hidden" : appInput.floating ? "floating" : "docked") : undefined}
        className={docked ? "shrink-0 px-3 pb-2 pt-1 sm:px-6" : !currentApp ? "px-6 pb-5 pt-2" : appInput.hidden ? "" : appInput.floating ? appStyles.floating : appStyles.docked}>
        <div className={CHAT_COL}>
          {!hideDel && goal?.status === "blocked" && (
            <GoalBlockedCard
              key={`${session.id}:${goal.goal_id}`}
              goal={goal}
              onAddDetails={isChannel ? undefined : () => textareaRef.current?.focus({ preventScroll: true })}
              onResume={() => g.setGoalStatus(session.id, "active", goal.goal_id)}
            />
          )}
          {session && !currentApp && session.type !== "delegation" && session.type !== "channel" && (
            <SessionRecapCard
              state={recap.state}
              onToggle={recap.toggle}
              onDismiss={recap.dismiss}
              onGenerate={recap.generateManual}
              onRunStep={runRecapStep}
              hasDraft={!!(input || dirty || target || delegated?.quotes.length)}
              onEditStep={step => {
                if (!sessionId || sessionId !== curSessionIdRef.current) return;
                setInput(value => value ? `${value}${value.endsWith("\n") ? "" : "\n"}${step}` : step);
                setMenu(null);
                recap.collapse();
                requestAnimationFrame(() => {
                  const editor = textareaRef.current;
                  if (editor && curSessionIdRef.current === sessionId) {
                    editor.focus({ preventScroll: true });
                    editor.setSelectionRange(editor.value.length, editor.value.length);
                  }
                });
              }}
              stepDisabled={
                parked || compacting || !!inputLockedReason
                || isSyncReadonly(session) || !!session.agent_readonly
              }
            />
          )}
          {/* V2 P2-1: execution-time suggestions sit directly above the
              composer. 2026-11-16：context.pressure（压缩预警卡）在 turn
              运行中也显示——预警的价值恰在长工具 turn 中跨过阈值时，旧的
              !running 全隐藏让它永远迟到；其余卡的动作会与 running turn
              竞态，维持 turn 结束后显示（runSuggestionAction 对 running 中
              点压缩也有 busy 提示兜底）。 */}
          {session &&
            (running
              ? visibleSuggestions.filter((s) => s.id === "context.pressure")
              : visibleSuggestions
            ).length > 0 && (
            <SessionSuggestions
            hideDuringCompact={compacting}
              suggestions={
                running
                  ? visibleSuggestions.filter((s) => s.id === "context.pressure")
                  : visibleSuggestions
              }
              busyId={suggestBusy}
              onAction={(s) => void runSuggestionAction(s)}
              onDismiss={dismissSuggestion}
            />
          )}
          {!docked && !currentApp && session.type !== "delegation" && (
            <div className="mb-2 flex flex-wrap gap-2 empty:hidden">{agentChipsEl}</div>
          )}

          {session && compaction && (
            <CompactionProgress key={`${session.id}:${compaction.startedAtMs ?? "active"}`}
              activity={compaction} connected={wsStatus === "live"} />
          )}
          {/* An app can hide its normal input and activity row while an
              interrupt stays actionable. Keep the same answer editor mounted. */}
          <div key="composer-session" hidden={appInput.hidden && !docked}>
              {currentApp?.activityTurn && !appInput.hidden && (
                <AppTurnLine key={currentApp.activityTurn.turnId} {...currentApp.activityTurn}
                  rows={sourceMessages} liveId={liveId} parked={parked} offline={wsStatus !== "live"} />
              )}
              {currentApp && !appInput.hidden && <div className="flex min-w-0 items-center gap-1 px-1 pt-1">
                {attachApp && !docked && <AppReference />}
                <HideAppInput state={appInput} />
              </div>}
              {/* 运行中侧问卡片（side-question-design.md §6）：独立于 transcript，
                  刷新即消失；渠道/委托回放会话不渲染。 */}
              {session && session.type !== "delegation" && session.type !== "channel" && (
                <BtwDock session={session} onCancel={cancelBtw} />
              )}
              {session?.type === "delegation" ? (
                <DelegationStatusBar session={session} />
              ) : isChannel && session ? (
                <ChannelStatusBar session={session} modelChip={channelModelChip} />
              ) : (
                composerBoxEl
              )}
            </div>
        </div>
      </div>
        </>
      )}
      {session && modAsks[session.id] && (
        // $.ui.ask 浮层(claude-code-mods-design.md §7.3):mod 的提问独立于
        // turn(interrupt),session 切走即不可见;回答经 engine 回发后乐观清卡。
        <ModAskCard
          ask={modAsks[session.id]!}
          onAnswer={(value) => sendModUiAnswer(session.id, modAsks[session.id]!.id, value)}
        />
      )}
      {guidanceTarget && delegatedClient && delegated && <DelegatedGuideDialog key={guidanceTarget.messageId}
        ownerTitle={session?.title ?? ""} selection={guidanceTarget} client={delegatedClient}
        mandates={delegated.surface.state.mandates} pending={delegated.surface.state.pending}
        close={() => setGuidance(undefined)} onApplied={(id) => {
          setGuidance(undefined);
          delegated.surface.open({ id });
        }} />}
    </div>
  );
}
