"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ComputerAccess, ComputerAccessLink } from "./stream/ComputerAccess";
import { BrowserAccess, BrowserAccessLink } from "./stream/BrowserAccess";
import { X, Check, ArrowDown, Link2 } from "lucide-react";
import { useGinno } from "@/lib/store";
import { useRouter } from "next/navigation";
import { useSteerQueue } from "@/lib/steerQueue";
import { chatSkillScope } from "@/lib/chatSkillScope";
import { loadToolLabels } from "@/lib/toolLabels";
import * as api from "@/lib/runtime";
import { getLinkedSessions } from "@/lib/api/sessions";
import type { LinkedMentionEntry } from "@/components/chat/commandMenu";
import { isRemoteSession, isSyncReadonly } from "@/components/chat/remoteGuard";
import { pushNotice } from "@/lib/notice";
import { MAX_SEND_TEXT_BYTES, textByteLength } from "@/lib/limits";
import { useTranslations } from "next-intl";
import { agentHex } from "@/lib/theme";
import { hasPendingTool, type Block } from "@/components/chat/blocks";
import type { SessionCompaction } from "./compactionState";
import { CompactionProgress } from "./stream/CompactionProgress";
import { LiveRunBlock } from "./RunBlocks";
import { SummarizeModal } from "./SummarizeModal";
import { ConfirmModal } from "@/components/ConfirmModal";
import {
  applySelection,
  mentionDisplayMap,
  mentionDisplayToken,
  buildMenuItems,
  detectTrigger,
  firstEnabledIndex,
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
import { useRunActions } from "./useRunActions";
import { useModelPick } from "./useModelPick";
import { useSummarizeFlow } from "./useSummarizeFlow";
import { ModAskCard, type ModAskState } from "./mod/ModAskCard";
import type { ModBandGroup } from "./mod/ModBand";
import { DelegationStatusBar } from "./stream/DelegationStatusBar";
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
import { useTranscriptViewport } from "./stream/useTranscriptViewport";
import { useMcpAppTranscript } from "./mcpApps/McpAppPreviewContext";
import { SessionSuggestions } from "./SessionSuggestions";
import { DistillMenu, type DistillKind } from "./DistillMenu";
import { DelegatedFeedbackCards } from "./delegated/DelegatedFeedback";
import { DelegatedProgressCards } from "./delegated/DelegatedProgressCard";
import { DelegatedGuideDialog, type SessionGuidance } from "./delegated/DelegatedGuideDialog";
import { DelegatedQuoteChips } from "./delegated/DelegatedQuoteChips";
import type { useDelegatedWorkspace } from "./delegated/useDelegatedWorkspace";
import { splitDelegatedQuotes } from "@/lib/delegatedReferences";

const EMPTY_TRANSCRIPT: ChatMsg[] = [];

type PendingComposerSend = { sid: string; userMsgId: string; turnId: string; socket?: WebSocket };

function canReplaceMissingSession(session: SessionMeta) {
  // Scoped credentials and execution restrictions cannot be reconstructed from
  // the public session metadata. Only ordinary local chats can be replaced.
  return (!session.type || session.type === "main" || session.type === "quick")
    && !session.channel && !session.remote_peer && !session.parent_session_id && !session.workflow_id
    && (!session.memory_mode || session.memory_mode === "native")
    && !session.session_mcp?.length && !session.env_passthrough_keys?.length
    && !session.skill_dirs?.length && !session.restrict_tools?.length && !session.tool_policy;
}

export function ChatStream({
  session,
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
    if (!dismissed?.size) return rows;
    const visible: ChatMsg[] = [];
    for (const message of rows) {
      const indexes = message.role === "system" ? dismissed.get(message.id) : undefined;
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

  // @session/@result 候选拉取（见上 state 注释）。
  useEffect(() => {
    if (!session?.id) return;
    let alive = true;
    const sid = session.id;
    const pull = async () => {
      try {
        const r = await getLinkedSessions(sid);
        if (!alive || !r?.ok) return;
        setLinkedMembers(
          (r.members ?? []).map((m) => ({
            id: m.id,
            title: m.title,
            type: m.type,
            rel: m.rel,
            liveStatus: m.live_status,
          })),
        );
      } catch {
        /* sidecar 不可达：保留上次候选 */
      }
    };
    void pull();
    const t = setInterval(() => void pull(), 30_000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [session?.id]);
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
  useEffect(() => {
    const was = wasCompactingRef.current;
    wasCompactingRef.current = compacting;
    const sid = session?.id;
    if (!was || compacting || !sid) return;
    setContextReload((n) => n + 1);
    void api
      .getSessionUsage(sid)
      .then((r) => {
        const ctx = (r as { context?: ContextState | null } | null)?.context;
        if (ctx) onContextChange?.(ctx);
      })
      .catch(() => {
        /* 下一次 usage 帧会校正 */
      });
  }, [compacting, session?.id, onContextChange]);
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
  const {
    scrollRef, innerRef, stickRef, resetTranscriptWindowRef, hasLater, showJumpLatest,
    onWindowEndChange, noteScrollInput, trackScrollPosition, pinToBottom, jumpToLatest: jumpViewportToLatest,
  } = useTranscriptViewport({ messages, sessionId });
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
    mapHistory, loadHistory, retryInitialHistory, hasOlderHistory, historyRevision,
  } = useChatStreamEngine({
    g, steerQ, session, onUsageChange, onContextChange, propose,
    input, attachments, fileAttachments, target,
    setTranscript, setRuns, setLiveId, setWsStatus, setPermission, setPropose,
    setStreamAgent, setServerRunning, setCompaction, setInput, setAttachments, setTarget, setMenu,
    setFileAttachments, setComposerHint, setProposeResult, setModBands, setModAsks,
    connectRef, textareaRef, sumPendingRef,
    pinToBottom, uploadOneDoc, attachOne, attemptSend, onSessionMissing, recomputeMenu,
    finishSynthesisWait,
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

  // V2 P2-1 execution-time suggestions（状态/加载/动作在 useSuggestions 内）。
  const { suggestBusy, visibleSuggestions, dismissSuggestion, runSuggestionAction } =
    useSuggestions({
      g, session, running, target, attemptSend, showComposerHint, setModelOpen, reportDistill,
      reloadKey: contextReload,
    });

  // A pending ask_user card parks the turn on an interrupt exactly like a
  // permission prompt: while parked, a stray Escape must not cancel it and
  // the composer waits — the card's 跳过 is the deliberate exit.
  const questionPending = messages.some((m) =>
    m.blocks.some((b) => b.kind === "question" && b.status === "pending"),
  );
  const parked = !!permission || !!propose || questionPending;

  // The displayed session's queued steer entries, read live from the shared hook
  // (it re-renders this component whenever the queue changes).
  const steerItems = session ? steerQ.itemsFor(session.id) : [];

  // Composer 发送管线（输入历史 / parked 分派 / steering 排队 / 首页懒建）。
  const { send, historyFor, inputHistoryRef, creating: homeCreating } = useComposerSend({
    g, session, delegatedQuotes: delegated?.quotes, clearDelegatedQuotes: delegated?.clearQuotes, input, setInput, attachments, setAttachments,
    fileAttachments, setFileAttachments, target, setTarget, setMenu,
    parked, permission, propose, imagesReading, showComposerHint, attemptSend,
    isReplacingSession: (sid) => replacingSessions.current.has(sid),
    pendingModelSave: modelPick.pendingModelSave,
    onSubmit: jumpToLatest,
    storeRef, busyBySessionRef, mentionsRef, enqueueSteer, respond, respondPropose,
    answerQuestion, homeCreatingRef, homeModel, pendingMounts, resetPendingMounts,
    curSessionIdRef, connectSession, pendingDocsRef, pendingPathsRef,
    uploadOneDoc, attachOne, waitForSocketOpen,
    compactionRef, draftCacheRef,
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

  function onSessionMissing(sid: string, socket?: WebSocket, turnId?: string): boolean {
    if (replacingSessions.current.has(sid)) return true;
    const pending = pendingComposerSend.current;
    // An unknown-session handshake can only reject sends on that same socket.
    // A reconnect cannot prove that the previous socket's invoke was rejected.
    if (pending?.sid !== sid || (pending.socket && pending.socket !== socket) || (turnId && pending.turnId !== turnId)) {
      return false;
    }
    const message = (storeRef.current[sid] ?? []).find((m) => m.id === pending.userMsgId && m.turnId === pending.turnId);
    pendingComposerSend.current = null;
    if (session?.id !== sid || !canReplaceMissingSession(session) || !message?.sendPayload || message.status !== "sending"
        || splitDelegatedQuotes(message.sendPayload.text).references.length) {
      return false;
    }
    const payload = message.sendPayload;
    replacingSessions.current.add(sid);
    const live = liveBySessionRef.current[sid];
    liveBySessionRef.current[sid] = null;
    busyBySessionRef.current[sid] = false;
    storeRef.current[sid] = (storeRef.current[sid] ?? []).filter((m) => m.id !== live || m.blocks.length > 0);
    syncDisplay(sid);

    void (async () => {
      try {
        const replacement = await g.newSession(payload.agentId ?? session.agent_id ?? undefined, {
          provider: session.provider,
          model: session.model,
          thinking_effort: session.thinking_effort,
          project_slug: session.project_slug,
          context_folders: session.context_folders,
          primary_folder: session.primary_folder,
          type: session.type === "quick" ? "quick" : undefined,
          replaceMissingSessionId: sid,
        });
        if (!replacement) {
          failSend(sid, message.id, "replacementFailed");
          return;
        }
        connectSession(replacement.id);
        await waitForSocketOpen(replacement.id);
        attemptSend(replacement.id, payload);
        pushNotice("info", tc("composer.replacedSession"), { inbox: false });
      } finally {
        replacingSessions.current.delete(sid);
      }
    })();
    return true;
  }

  function failSend(sid: string, uid: string, reason: string) {
    storeRef.current[sid] = (storeRef.current[sid] ?? []).map((m) =>
      m.id === uid ? { ...m, status: "failed" as const, failReason: reason } : m,
    );
    syncDisplay(sid);
  }

  /**
   * Post one user turn. The user bubble is created up-front and carries the
   * full send payload, so a failed delivery shows a red ❗ and can be retried
   * (or re-edited) without losing content. Passing `userMsgId` reuses an
   * existing failed bubble in place (retry); otherwise a new one is appended.
   */
  function attemptSend(sid: string, payload: SendPayload, userMsgId?: string, fromComposer = false) {
    if (compactionRef.current[sid]) {
      if (userMsgId) {
        storeRef.current[sid] = (storeRef.current[sid] ?? []).map((m) =>
          m.id === userMsgId && m.status === "sending"
            ? { ...m, status: "failed" as const, failReason: "compacting" } : m,
        );
        syncDisplay(sid);
      }
      showComposerHint(tc("composer.compactingPlaceholder"));
      return;
    }
    // On retry reuse the original turnId — the server sets HumanMessage.id = turn_id,
    // so resending the same id lets LangGraph's add_messages deduplicate the user
    // message in the checkpoint (update-in-place rather than append).
    const original = userMsgId ? (storeRef.current[sid] ?? []).find((m) => m.id === userMsgId) : undefined;
    const turnId = original?.turnId ?? newTurnId();
    const guessName = agentById(payload.agentId)?.name ?? "Agent";
    const userBlocks: Block[] = [
      ...payload.files.map((f) => ({
        kind: "file" as const,
        fileId: f.id,
        name: f.name,
        path: f.path,
        fileKind: f.kind,
      })),
      ...payload.images.map((a) => ({ kind: "image" as const, url: a.preview, name: a.name })),
      ...(payload.text ? [{ kind: "text" as const, text: payload.text }] : []),
    ];
    const uid = userMsgId ?? mid();
    const sock = socketsRef.current[sid];
    const missing = missingSessionsRef.current.has(sid);
    const sockReady = !missing && sock?.readyState === WebSocket.OPEN;
    const canReplace = (fromComposer || original?.failReason === "replacementFailed")
      && session?.id === sid && canReplaceMissingSession(session) && !splitDelegatedQuotes(payload.text).references.length;

    // 超大文本前置拦截（D11）：后端 WS 对 >1MB 文本帧回 error 事件（uvicorn
    // 层 >16MB 直接 1009 断连）——与其发出后收到报错，发送前就拦下并给
    // 可见失败原因，payload 保留可编辑/重试。
    if (textByteLength(payload.text) > MAX_SEND_TEXT_BYTES) {
      storeRef.current[sid] = userMsgId
        ? (storeRef.current[sid] ?? []).map((m) =>
            m.id === userMsgId
              ? { ...m, status: "failed" as const, failReason: "textTooLong" }
              : m,
          )
        : [
            ...(storeRef.current[sid] ?? []),
            {
              id: uid,
              role: "user" as const,
              blocks: userBlocks,
              turnId,
              agentId: payload.agentId,
              status: "failed" as const,
              failReason: "textTooLong",
              sendPayload: payload,
            },
          ];
      syncDisplay(sid);
      return;
    }

    if (canReplace) {
      pendingComposerSend.current = { sid, userMsgId: uid, turnId, socket: sockReady ? sock : undefined };
    }
    if (!sockReady) {
      // 断线窗口发送（2026-11-07 /compact「连接断开——未送达」实案）：
      // 断开后前端固定 3s 重连 + 握手，此前一击即标 connNotReady 太早。
      // 先以 sending 落位并轮询等连接（6s > 3s 重连 + 握手余量；不用
      // waitForSocketOpen——重连 timer 未走到时旧 armSocketReady promise
      // 已 reject，它会立即误判 false）。连上即以原 turnId 重走 attemptSend
      // （existingTurn 复用，LangGraph add_messages 按 id 幂等）；超时仍断
      // 才标 connNotReady，红色感叹号重试兜底。等待期间不占 busy 锁；
      // 气泡若被撤回/编辑（status 离开 sending）则放弃补发。
      storeRef.current[sid] = userMsgId
        ? (storeRef.current[sid] ?? []).map((m) =>
            m.id === userMsgId
              ? { ...m, turnId, status: "sending" as const, sendPayload: payload }
              : m,
          )
        : [
            ...(storeRef.current[sid] ?? []),
            {
              id: uid,
              role: "user" as const,
              blocks: userBlocks,
              turnId,
              agentId: payload.agentId,
              status: "sending" as const,
              sendPayload: payload,
            },
          ];
      syncDisplay(sid);
      if (missing) {
        if (!canReplace || !onSessionMissing(sid)) failSend(sid, uid, "sessionUnavailable");
        return;
      }
      // Reconnect window: 60s (was 6s — 2026-11-09 user repro: sidecar cold
      // start / post-sleep WKWebView reconnect takes longer than 6s, the
      // short window produced false "未送达" marks while the socket was
      // merely still coming up). The bubble keeps its sending state (still
      // cancellable via edit/recall); the red retry badge only appears when
      // the socket truly stayed down for a minute.
      const deadline = Date.now() + 60_000;
      const waitOpen = (): Promise<boolean> => {
        if (missingSessionsRef.current.has(sid)) return Promise.resolve(false);
        const s = socketsRef.current[sid];
        if (s?.readyState === WebSocket.OPEN) return Promise.resolve(true);
        if (Date.now() >= deadline) return Promise.resolve(false);
        return new Promise((res) => setTimeout(() => void waitOpen().then(res), 400));
      };
      void waitOpen().then((open) => {
        const cur = (storeRef.current[sid] ?? []).find((m) => m.id === uid);
        if (!cur || cur.status !== "sending" || replacingSessions.current.has(sid)) return;
        if (!open) {
          failSend(sid, uid, "connNotReady");
          return;
        }
        attemptSend(sid, payload, uid, !!canReplace);
      });
      return;
    }

    const live = mid();
    busyBySessionRef.current[sid] = true;
    seenTurnStartRef.current[sid] = true;
    streamAgentRef.current[sid] = payload.agentId;
    const liveBubble: ChatMsg = {
      id: live,
      role: "assistant",
      blocks: [],
      agentId: payload.agentId,
      agentName: guessName,
      turnId,
    };
    storeRef.current[sid] = userMsgId
      ? // Retry: keep the old user bubble and its response history untouched,
        // append a NEW user bubble at the tail with the same payload, followed
        // by a fresh assistant placeholder. This preserves the conversation
        // trail instead of mutating history in place.
        ((store) => {
          const orig = store.find((m) => m.id === userMsgId);
          if (!orig) {
            // Original bubble gone — append fresh user + live
            return [
              ...store,
              {
                id: uid,
                role: "user" as const,
                blocks: userBlocks,
                turnId,
                agentId: payload.agentId,
                status: "sending" as const,
                sendPayload: payload,
              },
              liveBubble,
            ];
          }
          // 团队投递复用 turnId，替换同一气泡并清空上次归并结果。
          if (orig.teamDelivery) {
            return [
              ...store.map((m) => m !== orig ? m : {
                ...orig, turnId, status: "sending" as const, failReason: undefined,
                teamDelivery: undefined,
                teamDeliveries: orig.teamDeliveries?.filter((r) => r.receipt !== "failed"),
              }),
              liveBubble,
            ];
          }
          // Append new user bubble + live bubble at the tail; leave everything
          // before untouched (old turns stay in the conversation trail).
          return [
            ...(orig.status === "sending" ? store.filter((m) => m !== orig) : store),
            { ...orig, id: uid, turnId, status: "sending" as const, failReason: undefined },
            liveBubble,
          ];
        })(storeRef.current[sid] ?? [])
      : [
          ...(storeRef.current[sid] ?? []),
          {
            id: uid,
            role: "user" as const,
            blocks: userBlocks,
            turnId,
            agentId: payload.agentId,
            status: "sending" as const,
            sendPayload: payload,
          },
          liveBubble,
        ];
    liveBySessionRef.current[sid] = live;
    syncDisplay(sid);
    try {
      sock!.send(
        JSON.stringify({
          type: "invoke",
          message: payload.text,
          agent_id: payload.agentId,
          turn_id: turnId,
          images: payload.images.map((a) => ({ data: a.data, media_type: a.mediaType, name: a.name })),
          files: payload.files.map((f) => ({ id: f.id, name: f.name, path: f.path })),
          ...(payload.mentions.length
            ? { mentions: payload.mentions.map(({ kind, id }) => ({ kind, id })) }
            : {}),
        }),
      );
      // Only a send that actually went out gets stamped — a turn.state answer
      // to a probe we sent earlier is older than this turn and must not judge
      // it (see probeSeqRef).
      sendSeqRef.current[sid] = ++ioSeqRef.current;
    } catch {
      // sock.send throws when the socket flipped to CLOSING/CLOSED between the
      // readyState check and here. Drop the assistant placeholder and mark the
      // user bubble failed — the payload on it keeps retry/re-edit lossless.
      busyBySessionRef.current[sid] = false;
      liveBySessionRef.current[sid] = null;
      storeRef.current[sid] = (storeRef.current[sid] ?? [])
        .filter((m) => m.id !== live);
      failSend(sid, uid, "connLost");
    }
  }


  /** Shared success/error surfacing for both distill entry points. The API
   *  returns `{detail:{error}}` on 4xx/5xx (FastAPI HTTPException body). */
  function reportDistill(
    r: { ok?: boolean; path?: string; page?: string; vault_id?: string; reused?: boolean; error?: string; detail?: { error?: string } },
    kind: "skill" | "kb",
  ) {
    if (r?.ok && r.path) {
      const page = r.page;
      const draft = page && new URLSearchParams({ page, vault: r.vault_id || "", draft: "1" });
      pushNotice(
        "success",
        tc(kind === "kb" ? (r.reused ? "distill.kbExisting" : "distill.kbDone") : "distill.skillDone", { path: r.path }),
        { source: "general", duration: 12000, ...(draft && {
          action: { label: tc("distill.openDraft"), onClick: () => router.push(`/kb?${draft}`) },
        }) },
      );
      return;
    }
    pushNotice("error", r?.detail?.error || r?.error || tc("distill.failed"), { source: "general" });
  }

  /** Skill / KB distillation (P1-2). Skill is deterministic server-side; KB
   *  fails cleanly when no knowledge vault is configured. */
  async function distillSessionTo(kind: "skill" | "kb") {
    const sid = session?.id;
    if (!sid || distillBusy) return;
    setDistillBusy(true);
    try {
      reportDistill(await api.distillSession(sid, kind), kind);
    } catch {
      pushNotice("error", tc("distill.failed"), { source: "general" });
    } finally {
      setDistillBusy(false);
    }
  }

  /** 「沉淀为…」 picker: workflow reuses the existing summarize-from-session
   *  flow (draft modal + create/run), not a separate implementation. */
  function pickDistill(kind: DistillKind) {
    if (kind === "workflow") {
      if (session) void openSummarize(session.id);
      return;
    }
    void distillSessionTo(kind);
  }

  const agentById = (id?: string | null) => g.agents.find((a) => a.id === id) ?? null;

  const isHome = !session;

  // ─── Command / mention autocomplete ────────────────────────────────────────
  // Re-evaluate whether the composer's current text+caret opens a menu. Called
  // on every input change and after programmatic edits (the "/" button).
  function recomputeMenu(text: string) {
    // 远端会话（审计 C2 fail-closed）：remote turn 只转发 user_text，
    // @mention / slash skill 到不了对端——菜单整体不弹（附件/slash 按钮
    // 已在 Composer 禁用，这里兜住键盘打 @ 与手打 "/" 的路径）。
    if (isRemoteSession(session)) {
      setMenu(null);
      return;
    }
    const caret = textareaRef.current?.selectionStart ?? text.length;
    const trigger = detectTrigger(text, caret);
    if (!trigger) {
      setMenu(null);
      return;
    }
    // artifact 菜单源 = 本会话条目在前 + 项目内其他会话条目（新会话也能
    // @ 到历史产物；去重按 id，选中走结构化 mention 精确解析）。
    const ownIds = new Set(g.artifacts.map((a) => a.id));
    const others = g.projectArtifacts.filter(
      (a) => !ownIds.has(a.id) && (!a.session_id || a.session_id !== session?.id),
    );
    // v1.3 话题：话题公共流主会话（type=team）也属于该团队——按 main 或 topics 命中。
    const team = session?.type === "team"
      ? plazaTeam ?? g.teams.find(
          (t) =>
            t.main_session_id === session.id ||
            (t.topics ?? []).some((tp) => tp.main_session_id === session.id),
        )
      : undefined;
    const teamMembers = session?.type === "team" ? team?.member_rows ?? [] : undefined;
    // @ 产物可见范围（独立空间）：团队主会话只见本团队产物——主会话 + 全部
    // 成员会话（含多会话）；无 session 归属的项目级产物保留。其他会话不变。
    const teamSessionIds = new Set<string>([
      team?.main_session_id ?? "",
      ...(team?.member_rows ?? []).flatMap((r) => r.session_ids?.length ? r.session_ids : [r.session_id]),
    ].filter(Boolean));
    const inTeamScope = (a: { session_id?: string | null }) =>
      !team || !a.session_id || teamSessionIds.has(a.session_id);
    const items = buildMenuItems(trigger, {
      skills: g.skills,
      agents: g.agents,
      // @session/@result 候选：LinkedSessionsChip 同款 members 投影
      // （linkedMembers state，见顶部 useEffect——打字路径零请求）。
      linkedSessions: linkedMembers,
      // @result 兜底候选（2026-11-05）：最近 20 个会话（引用任意历史会话的
      // 结论；@session 投递候选不受影响）。打字路径零请求——g.sessions 已在内存。
      recentSessions: [...(g.sessions ?? [])]
        .filter(
          (r) =>
            r.id !== (session?.id ?? null) &&
            (r.type ?? "") !== "subagent" &&
            !(r.type ?? "").startsWith("channel"),
        )
        .sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
        .slice(0, 20)
        .map((r) => ({ id: r.id, title: r.title, type: r.type, updated_at: r.updated })),
      artifacts: [...g.artifacts, ...others].filter(inTeamScope),
      sessionId: session?.id ?? null,
      teamMembers,
    });
    // P1-12：初始高亮落在首个**可选**项——blocked 成员排首位时，
    // active:0 会让高亮停在禁选项上，Enter 一击即中。
    const firstEnabled = firstEnabledIndex(items);
    setMenu(items.length ? { items, active: firstEnabled, trigger } : null);
  }

  // Insert the picked item, record its resolved mention, and refocus the caret
  // right after the inserted token (ready to type the prompt).
  function pickItem(item: MenuItem) {
    if (!menu) return;
    // P1-12：disabled（@ 投递的 blocked 成员）一律拒绝——鼠标侧已有守卫，
    // 但本函数也被键盘与程序化路径调用，入口再挡一次才是真禁选。
    if (item.disabled) return;
    // 远端会话（审计 C2）：recomputeMenu 已 fail-closed，菜单理论上开不了；
    // 这里再守一道（纵深防御，同 useModelPick 范式）——结构化 mention 在
    // remote turn 只会被当纯文本丢弃，不让它进输入框。
    if (isRemoteSession(session)) return;
    const caret = textareaRef.current?.selectionStart ?? input.length;
    const r = applySelection(input, caret, menu.trigger, item);
    let text = r.text;
    let newCaret = r.caret;
    // 显示形态化（2026-11-10 用户定稿）：mention 选中后输入框里插
    // 「emoji + 名」而非裸 `@kind:label` token（协议 token 经
    // mentionDisplayMap 在发送时还原，runtime 语义零改动）。
    if (r.mention) {
      const token = `@${r.mention.kind}:${r.mention.label} `;
      const display = mentionDisplayToken(r.mention.kind, r.mention.label);
      if (text.includes(token)) {
        text = text.replace(token, display);
        newCaret = r.caret - token.length + display.length;
        mentionDisplayMap.set(display, token);
      }
    }
    setInput(text);
    setMenu(null);
    if (r.mention && session) {
      const sid = session.id;
      const rest = (mentionsRef.current[sid] ?? []).filter(
        (m) => !(m.kind === r.mention!.kind && m.id === r.mention!.id),
      );
      mentionsRef.current[sid] = [...rest, r.mention];
    }
    // @agent also retargets the turn — same code path as the "Ask X" chips, so
    // the structured mention and agent_id never disagree from the UI.
    if (item.kind === "agent") setTarget(item.id);
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(r.caret, r.caret);
      }
    });
  }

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
  const composerBoxEl = (
    <Composer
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
      send={send}
      stopTurn={stopTurn}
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
      {/* V2 P1-2 「沉淀为…」: turn this session into a reusable skill / KB card
          / workflow. Kept out of the subagent and delegation (read-only) views
          ——渠道会话同属只读家族。 */}
      {session.type !== "subagent" && session.type !== "delegation" && !isChannel && (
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
      <div className={`relative flex flex-1 flex-col ${plazaTeam ? "min-h-32" : "min-h-0"}`}>
      <FindBar state={sessionFind} />
      <div
        ref={scrollRef}
        data-chat-scroll
        tabIndex={-1}
        onScroll={(event) => {
          trackScrollPosition(event.currentTarget);
          transcriptScrollInputRef.current?.();
        }}
        onWheel={(event) => {
          if (event.deltaY && !event.ctrlKey) handleTranscriptScrollInput(event.currentTarget, event.deltaY > 0);
        }}
        onTouchStart={(event) => { transcriptTouchY.current = event.touches[0]?.clientY ?? null; }}
        onTouchMove={(event) => {
          const previous = transcriptTouchY.current;
          const current = event.touches[0]?.clientY ?? null;
          transcriptTouchY.current = current;
          if (previous !== null && current !== null && previous !== current) {
            handleTranscriptScrollInput(event.currentTarget, current < previous);
          }
        }}
        onKeyDown={(event) => {
          if (event.target !== event.currentTarget &&
              !(event.target instanceof HTMLElement && event.target.hasAttribute("data-find-row"))) return;
          if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) {
            if (event.key === "Home" && !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey) {
              event.preventDefault();
              noteScrollInput(event.currentTarget, false);
              transcriptScrollInputRef.current?.(false, true);
              event.currentTarget.scrollTop = 0;
              return;
            }
            handleTranscriptScrollInput(event.currentTarget, ["ArrowDown", "PageDown", "End"].includes(event.key) ||
              (event.key === " " && !event.shiftKey));
          }
        }}
        className="flex-1 overflow-y-auto overscroll-contain px-6 py-6"
      >
        <div ref={innerRef} className={`${CHAT_COL} flex flex-col gap-5`}>
          {historyStatus.kind === "loading" && (
            <p role="status" className="py-4 text-center text-sm text-muted">
              {tc("history.loadingInitial")}
            </p>
          )}
          {historyStatus.kind === "failed" && (
            <div className="flex flex-wrap items-center justify-center gap-2 rounded-md border border-line2 px-3 py-2 text-sm">
              <p role="alert" className="text-muted">
                {historyStatus.error.kind === "http"
                  ? tc("history.initialHttpError", { status: historyStatus.error.status })
                  : historyStatus.error.kind === "connection"
                    ? tc("history.initialConnectionError")
                    : tc("history.initialInvalidResponse")}
              </p>
              <button
                type="button"
                onClick={() => { if (sessionId) retryInitialHistory(sessionId); }}
                className="rounded-md border border-line2 px-2 py-1 text-txt hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
              >
                {tc("history.retryInitial")}
              </button>
            </div>
          )}
          {historyStatus.kind === "ready" && sourceMessages.length === 0 && (
            <div className="py-16 text-center text-sm text-faint">
              {tc("empty.start")}
            </div>
          )}

          <TranscriptList
            key={sessionId}
            messages={messages}
            projection={projection}
            session={session}
            liveId={liveId}
            running={running}
            compacting={compacting}
            serverRunning={serverRunning}
            wsStatus={wsStatus}
            parked={parked}
            decideSubagentPlan={decideSubagentPlan}
            answerQuestion={answerQuestion}
            editResend={editResend}
            dismissFailed={dismissFailed}
            retryFailed={retryFailed}
            retryError={retryError}
            retryFromCheckpoint={retryFromCheckpoint}
            dismissContext={dismissContextChip}
            scrollRef={scrollRef}
            stickRef={stickRef}
            resetTranscriptWindowRef={resetTranscriptWindowRef}
            transcriptScrollInputRef={transcriptScrollInputRef}
            onWindowEndChange={onWindowEndChange}
            hasOlderHistory={hasOlderHistory}
            loadHistory={loadHistory}
            sendSessionText={(sid, text) => attemptSend(sid, { text, images: [], files: [], mentions: [], agentId: null })}
            delegationActions={delegatedClient && delegated ? {
              mandates: delegated.surface.state.mandates,
              guide: (selection) => setGuidance({ client: delegatedClient, selection }),
            } : undefined}
          />

          {delegatedClient && delegated && <DelegatedFeedbackCards snapshots={delegated.surface.state.mandates}
            client={delegatedClient} pending={delegated.surface.state.pending} error={Boolean(delegated.surface.state.error)} />}

          {delegatedClient && delegated && <DelegatedProgressCards snapshots={delegated.surface.state.mandates}
            client={delegatedClient} pending={delegated.surface.state.pending} />}

          {appActivity && (
            <p role="status" className="my-2 flex items-center justify-center gap-1.5 text-xs text-muted">
              <Link2 className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden />
              {tc("mcpApp.chatActivity", { app: appActivity })}
            </p>
          )}
          {runs.map((r) => (
            <LiveRunBlock
              key={r.id}
              run={r}
              onCancel={cancelRun}
              onPause={pauseRun}
              onContinue={continueRun}
              onRetry={retryRun}
              onRetryFromCheckpoint={retryRunFromCheckpoint}
              onDelete={(id) => setConfirmDelRun(id)}
            />
          ))}

        </div>
      </div>
      {(hasLater || showJumpLatest) && (
        <button
          onClick={(event) => {
            if (event.currentTarget === document.activeElement) scrollRef.current?.focus({ preventScroll: true });
            jumpToLatest();
          }}
          className="absolute bottom-3 left-1/2 z-10 flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-line2 bg-card px-3 py-1.5 text-xs text-muted shadow-lg hover:text-txt"
        >
          <ArrowDown className="h-3.5 w-3.5" />
          {tc("jumpLatest")}
        </button>
      )}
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
      {localRoot && <BrowserAccess key={`browser-${session.id}`} sid={session.id} running={running} parked={parked} hasDraft={!!input.trim()}
        draft={text => {
          setInput(current => current.trim() ? current : text);
          requestAnimationFrame(() => textareaRef.current?.focus());
        }} />}
      {permission && (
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

      {/* composer */}
      <div className="px-6 pb-5 pt-2">
        <div className={CHAT_COL}>
          {!hideDel && goal?.status === "blocked" && (
            <GoalBlockedCard
              key={`${session.id}:${goal.goal_id}`}
              goal={goal}
              onAddDetails={isChannel ? undefined : () => textareaRef.current?.focus({ preventScroll: true })}
              onResume={() => g.setGoalStatus(session.id, "active", goal.goal_id)}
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
          {session.type !== "delegation" && (
            <div className="mb-2 flex flex-wrap gap-2 empty:hidden">{agentChipsEl}</div>
          )}

          {session && compaction && (
            <CompactionProgress key={`${session.id}:${compaction.startedAtMs ?? "active"}`}
              activity={compaction} connected={wsStatus === "live"} />
          )}
          <div key="composer-session">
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
