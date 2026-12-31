"use client";

// useChatStreamEngine — ChatStream 的运行时引擎（自 ChatStream.tsx 机械拆出，
// 行为零变化）：per-session 持久 store/socket 的全部 ref、WS 生命周期
// （连接/重连/ping/静默关闭）、session 切换 effect、服务端事件 reducer
// （handle）、steer 队列管线，以及权限/提案/问答/重试等 socket 动作。
//
// 纯结构搬移：函数体与原文件逐字一致。原组件作用域里的状态 setter、共享
// ref 与提升声明的函数（attemptSend/pinToBottom/uploadOneDoc/attachOne/
// recomputeMenu/finishSynthesisWait）改为经 deps 解构注入——名字不变，
// 闭包语义与原来逐 render 重建一致。syncDisplay 所镜像的 React 状态仍
// 由组件持有，这里只负责写入。
//
// 内聚主题拆到 engine/ 子模块（ctx 全量注入，主文件每 render 组装一次）：
// engine/handle（事件 reducer）、engine/connect（socket 就绪/历史对账）、
// engine/steer（steer 队列管线）、engine/actions（权限/重试等 socket 动作）。
// 本文件保留 ref 表、syncDisplay、WS 连接生命周期与 session 切换编排。

import type { CodeModeApprovalTarget } from "./codeModeApproval";
import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import type { CompactionActivity, SessionCompaction } from "./compactionState";
import { pendingInteraction, protectedContent, SessionResourceManager, type MemoryProtection, type ResourceProbe } from "@/lib/sessionResources";
import { useGinno } from "@/lib/store";
import { useSteerQueue } from "@/lib/steerQueue";
import { type ResolvedMention } from "@/components/chat/commandMenu";
import { useEventI18nText } from "@/components/chat/blocks";
import { registerModPanePressSender } from "@/components/chat/mod/paneBus";
import {
  getDevSwapRun,
  markDevSwapResultDelivered,
  subscribeDevSwap,
} from "@/lib/devswap/bus";
import type { ModBandGroup } from "@/components/chat/mod/ModBand";
import type { ModAskState } from "@/components/chat/mod/ModAskCard";
import type {
  ContextState,
  SessionMeta,
  SessionUsage,
  WorkflowRun,
} from "@/lib/types";
import {
  type Attachment,
  type ChatMsg,
  type FileAttachment,
  type PermissionPrompt,
  type SendPayload,
  type VersionPropose,
} from "./streamCore";
import {
  MenuState,
  ProposeResult,
  WsStatus,
  type EngineCtx,
} from "./engine/ctx";
import {
  armSocketReady as armSocketReadyImpl,
  waitForSocketOpen as waitForSocketOpenImpl,
  abandonLiveTurn as abandonLiveTurnImpl,
  mapHistory as mapHistoryImpl,
  reconcileTurnFromHistory as reconcileTurnFromHistoryImpl,
} from "./engine/connect";
import {
  appendLiveHistory, HISTORY_LOADING, HISTORY_READY, readHistory,
  type HistoryLoadStatus, type HistoryReadOptions, type HistoryState,
} from "./engine/history";
import {
  dropAbsorbedSteers as dropAbsorbedSteersImpl,
  dropSteer as dropSteerImpl,
  enqueueSteer as enqueueSteerImpl,
  flushSteerQueue as flushSteerQueueImpl,
  liveTurnIdFor as liveTurnIdForImpl,
  recallSteers as recallSteersImpl,
  requeueSteersOnResume as requeueSteersOnResumeImpl,
  steerFrameSender as steerFrameSenderImpl,
} from "./engine/steer";
import {
  createDisplayScheduler,
  markDelivered as markDeliveredImpl,
  adoptOrphanStream as adoptOrphanStreamImpl,
  ensureLive as ensureLiveImpl,
  mutateLive as mutateLiveImpl,
  handle as handleImpl,
  cancelPendingReplyNotice as cancelPendingReplyNoticeImpl,
} from "./engine/handle";
import {
  retryFailed as retryFailedImpl,
  editResend as editResendImpl,
  dismissFailed as dismissFailedImpl,
  retryError as retryErrorImpl,
  retryFromCheckpoint as retryFromCheckpointImpl,
  respond as respondImpl,
  stopTurn as stopTurnImpl,
  respondPropose as respondProposeImpl,
  answerQuestion as answerQuestionImpl,
  decideSubagentPlan as decideSubagentPlanImpl,
  sendModUiPress as sendModUiPressImpl,
  sendModUiAnswer as sendModUiAnswerImpl,
} from "./engine/actions";
import { createOpenSessionSocketNow } from "./engine/socketOpen";
import { createSessionHistoryOps } from "./engine/sessionHistory";
import { useActivityChannel } from "./engine/activityChannel";
import { saveTabText } from "./engine/tabText";
import { useSessionDraftSwitch } from "./engine/sessionSwitch";
import { btwClearSession } from "./btwStore";
import { cancelBtw as cancelBtwImpl, sendBtw as sendBtwImpl } from "./engine/btwActions";

export interface EngineDeps {
  g: ReturnType<typeof useGinno>;
  steerQ: ReturnType<typeof useSteerQueue>;
  session: SessionMeta | null;
  onUsageChange?: (u: SessionUsage) => void;
  onContextChange?: (c: ContextState) => void;
  permission: PermissionPrompt | null;
  propose: VersionPropose | null;
  input: string;
  attachments: Attachment[];
  fileAttachments: FileAttachment[];
  /** composer 当前的手选目标（首页「问 X」chip / peer:<slug>）；只用于草稿槽存取。 */
  target: string | null;
  setTranscript: (sid: string | null, rows: ChatMsg[], history: HistoryLoadStatus) => void;
  setRuns: (v: WorkflowRun[] | ((p: WorkflowRun[]) => WorkflowRun[])) => void;
  setLiveId: (v: string | null | ((p: string | null) => string | null)) => void;
  setWsStatus: (v: WsStatus | ((p: WsStatus) => WsStatus)) => void;
  setPermission: (v: PermissionPrompt | null | ((p: PermissionPrompt | null) => PermissionPrompt | null)) => void;
  setPropose: (v: VersionPropose | null | ((p: VersionPropose | null) => VersionPropose | null)) => void;
  setStreamAgent: (v: string | null | ((p: string | null) => string | null)) => void;
  setServerRunning: (v: boolean | ((p: boolean) => boolean)) => void;
  setCompaction: React.Dispatch<React.SetStateAction<SessionCompaction | null>>;
  setInput: (v: string | ((p: string) => string)) => void;
  setAttachments: (v: Attachment[] | ((p: Attachment[]) => Attachment[])) => void;
  setTarget: (v: string | null | ((p: string | null) => string | null)) => void;
  setMenu: (v: MenuState | null | ((p: MenuState | null) => MenuState | null)) => void;
  setFileAttachments: (v: FileAttachment[] | ((p: FileAttachment[]) => FileAttachment[])) => void;
  setComposerHint: (v: string | null | ((p: string | null) => string | null)) => void;
  setProposeResult: (
    v: ProposeResult | null | ((p: ProposeResult | null) => ProposeResult | null),
  ) => void;
  // Claude Code Mods band 插槽(claude-code-mods-design.md §7.1):按 sid 存
  // 的 band 分段数组(每 mod 一段,各有 generation),渲染归 ChatStream
  // (composer 内),store 不参与。
  setModBands: (
    v:
      | Record<string, ModBandGroup[]>
      | ((p: Record<string, ModBandGroup[]>) => Record<string, ModBandGroup[]>),
  ) => void;
  // $.ui.ask(claude-code-mods-design.md §7.3):按 sid 存的待答问题(同一会话
  // 同时最多展示最新一条),渲染归 ChatStream 浮层 ModAskCard。
  setModAsks: (
    v:
      | Record<string, ModAskState | null>
      | ((p: Record<string, ModAskState | null>) => Record<string, ModAskState | null>),
  ) => void;
  // Refs owned by the component (shared with composer / scroll code there).
  connectRef: { current: () => void };
  textareaRef: { current: HTMLTextAreaElement | null };
  sumPendingRef: { current: string | null };
  // Hoisted function declarations from the component body (safe to pass:
  // function declarations are initialized before the hook call runs).
  pinToBottom: (frames?: number) => void;
  uploadOneDoc: (sid: string, f: File, tmpId: string) => Promise<FileAttachment | null>;
  attachOne: (sid: string, p: string, tmpId: string) => Promise<FileAttachment | null>;
  attemptSend: (sid: string, payload: SendPayload, userMsgId?: string) => void;
  onSessionMissing: (sid: string, socket: WebSocket, turnId?: string) => boolean;
  recomputeMenu: (text: string) => void;
  finishSynthesisWait: (id: string) => Promise<void>;
}

// Draft slot id for the session-less landing view (ChatStream 共用：上传完成的
// 文件回执要按 slot 归还，不能串会话）。
export const HOME_SLOT = "__home__";

/** 首页草稿槽 id：未选人 = HOME_SLOT；从某人名下进入 = 按人隔离的槽。 */
export function draftSlotOf(agentId: string | null | undefined): string {
  return agentId ? `draft:${agentId}` : HOME_SLOT;
}

/** 是否首页草稿槽（HOME_SLOT 或按人隔离的 draft:<id>）——不是任何真实会话。 */
export function isDraftSlot(slot: string | null | undefined): boolean {
  return slot === HOME_SLOT || (typeof slot === "string" && slot.startsWith("draft:"));
}

const EMPTY_MESSAGES: ChatMsg[] = [];
const EMPTY_RUNS: WorkflowRun[] = [];

export function useChatStreamEngine(deps: EngineDeps) {
  const {
    g, steerQ, session, onUsageChange, onContextChange, permission, propose,
    input, attachments, fileAttachments, target,
    setTranscript, setRuns, setLiveId, setWsStatus, setPermission, setPropose,
    setStreamAgent, setServerRunning, setCompaction, setInput, setAttachments, setTarget, setMenu,
    setFileAttachments, setComposerHint, setProposeResult, setModBands, setModAsks,
    connectRef, textareaRef, sumPendingRef,
    pinToBottom, uploadOneDoc, attachOne, attemptSend, onSessionMissing, recomputeMenu, finishSynthesisWait,
  } = deps;

  // steerQ 本身每 render 新建（useSteerQueue 返回一个字面量对象），但其方法都是
  // useCallback 稳定引用；取出 clear 才能安全地进 effect 依赖。
  const { clear: clearSteerQueue } = steerQ;

  // ---- i18n（chat 域 + 事件契约）----
  // 本 hook 处理 runtime 事件文本的落地：error / notice 等事件可带 i18n_key+params
  // （i18n-design.md §3 契约），落地时翻译，未命中回退原文。socket 回调闭包的
  // 生命周期长于单次 render，翻译句柄经 ref 镜像保持最新。
  const tc = useTranslations("chat");
  const tr = tc as unknown as {
    (key: string, values?: Record<string, string | number>): string;
    has(key: string): boolean;
  };
  const evText = useEventI18nText();
  const i18nRef = useRef({ tr, evText });
  i18nRef.current = { tr, evText };

  // liveIdRef mirrors liveId state for use inside callbacks without closure staleness
  const liveIdRef = useRef<string | null>(null);
  // Socket callbacks outlive session switches (per-session sockets stay open),
  // so they capture stale context — anything they need live must come from refs.
  const activeSidRef = useRef<string | null>(g.activeSessionId);
  activeSidRef.current = g.activeSessionId;
  // 切进某个会话时丢弃它待发的 reply 合并通知（P1-3）：30s 合并窗里可能正躺着
  // 这个会话的「回复完成」，用户既然已经切进来了，再弹就是纯打扰。
  // ReplyMergeWindow.cancel 的注释从 V2 起就写着 "e.g. user switched to the
  // session"，但直到本次修复**全仓库零调用点**——API 造好了没接线。
  useEffect(() => {
    cancelPendingReplyNoticeImpl(g.activeSessionId);
  }, [g.activeSessionId]);
  // socket-ready promises per sid (lazy-creation send awaits the socket).
  const socketReadyRef = useRef<
    Record<string, { promise: Promise<void>; resolve: () => void; reject: (e: unknown) => void }>
  >({});
  // Draft-slot tracking incl. the landing home ("__home__"); see switch effect.
  const prevSlotRef = useRef<string | null>(null);
  // Which session is currently shown; used by syncDisplay to skip background updates
  const curSessionIdRef = useRef<string | null>(null);
  // ─── Per-session persistent stores ─────────────────────────────────────────
  // Sockets stay open across session switches; only closed on unmount or delete.
  // Background sockets keep feeding their session's store; syncDisplay() mirrors
  // that into React state only when the session is currently displayed — so
  // switching back mid-reply shows the stream continuing live.
  const storeRef         = useRef<Record<string, ChatMsg[]>>({});
  const historyRef = useRef(new Map<string, HistoryState>());
  const liveBySessionRef = useRef<Record<string, string | null>>({});
  const socketsRef       = useRef<Record<string, WebSocket>>({});
  const missingSessionsRef = useRef(new Set<string>());
  const statusRef        = useRef<Record<string, "connecting" | "live" | "reconnecting" | "offline">>({});
  const permsRef         = useRef<Record<string, PermissionPrompt | null>>({});
  const proposeRef       = useRef<Record<string, VersionPropose | null>>({});
  const busyBySessionRef = useRef<Record<string, boolean>>({});
  // (The per-session steer queue ref now lives inside useSteerQueue.)
  // Auto-clear timer for the composer hint (one timer, hint is composer-global).
  const hintTimerRef     = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Per-session mirror of the `serverRunning` state (see syncDisplay).
  const serverRunningRef = useRef<Record<string, boolean>>({});
  const compactionRef = useRef<Record<string, CompactionActivity | null>>({});
  const streamAgentRef   = useRef<Record<string, string | null>>({});
  // Orphan-stream tracking: this instance adopted an ALREADY-RUNNING turn
  // (remount mid-turn — the user navigated to another page while a reply was
  // streaming). Its turn.start is never seen, so the live bubble ensureLive
  // creates would render as a SECOND section next to the history-rendered
  // partial bubble; message.end heals the split by reconciling from history.
  const orphanStreamRef  = useRef<Record<string, boolean>>({});
  // 孤儿流是否已认领服务端 turn id（见 mutateLive 的认领逻辑）
  const adoptedTurnRef   = useRef<Record<string, boolean>>({});
  // auto-retry 瞬态提示（stream.auto_retry notice）当前落在 live 气泡里的
  // 精确文本块（含分隔符）。新一轮重试到来时原位替换（不 append 堆叠）；
  // 恢复出流（token/thinking delta）即撤行。见 notice case。
  const retryNoticeRef   = useRef<Record<string, string | null>>({});
  const seenTurnStartRef = useRef<Record<string, boolean>>({});
  const pingTimerRef     = useRef<Record<string, ReturnType<typeof setInterval> | null>>({});
  const watchTimerRef    = useRef<Record<string, ReturnType<typeof setInterval> | null>>({});
  // Post-reconnect turn_state fallback: if the server never answers (older
  // runtime), the in-flight turn is abandoned after a grace period.
  const reconcileTimerRef = useRef<Record<string, ReturnType<typeof setTimeout> | null>>({});
  const reconnTimerRef   = useRef<Record<string, ReturnType<typeof setTimeout> | null>>({});
  const lastSeenRef      = useRef<Record<string, number>>({});
  // Who spoke last on this session's socket — our `turn_state` probe or our
  // invoke? A turn.state answer describes the session as of the moment the
  // SERVER handled the probe, so a send that went out after the probe cannot be
  // judged by it. Without this ordering, the first message of a brand-new
  // session (socket opened by the send itself: probe at t0, invoke at t0+13ms,
  // both before the turn registers server-side) is reconciled against a
  // /history that has no checkpoint yet and stamped 「未送达」 while it is in
  // fact running (2026-09-21, session 52d54d…). Monotonic counter, not
  // Date.now() — the two can land in the same millisecond.
  const ioSeqRef         = useRef(0);
  const probeSeqRef      = useRef<Record<string, number>>({});
  const sendSeqRef       = useRef<Record<string, number>>({});
  // Unsent input + attachments + resolved mentions saved per session on switch.
  // `files` joined the draft with steer-attachments v2: a recalled steer whose
  // session is not the displayed one parks its file chips here too, so switching
  // back restores them instead of dropping them on the floor.
  // target（首页手选的执行方 chip）随草稿槽走（P01-01/P02-01：往返后草稿的手选
  // 身份仍在）；发送成功后由 createAndSend 清掉——那份草稿已被消费。
  const draftCacheRef    = useRef<Record<string, {
    input: string; attachments: Attachment[]; files?: FileAttachment[]; mentions?: ResolvedMention[];
    target?: string | null; mounts?: { ids: string[]; primary: string | null };
    /** 首页待上传的延迟附件（文档 / 路径），随草稿槽存取（P03-05）。 */
    pendingDocs?: Array<{ file: File; tmpId: string }>;
    pendingPaths?: Array<{ path: string; tmpId: string }>;
  }>>({});
  // Resolved @mentions picked from the autocomplete menu, keyed by session id.
  // Pruned on every input change (edited-away token → dropped mention) and
  // sent along with the invoke payload as the authoritative structured list.
  const mentionsRef      = useRef<Record<string, ResolvedMention[]>>({});
  // In-chat live workflow runs bound to each session (design A: run 回到对话)
  const runsBySessionRef = useRef<Record<string, WorkflowRun[]>>({});
  // Docs/native paths dropped while on the landing home (no session yet):
  // buffered with optimistic chips, uploaded right after lazy creation.
  const pendingDocsRef = useRef<Array<{ file: File; tmpId: string }>>([]);
  const pendingPathsRef = useRef<Array<{ path: string; tmpId: string }>>([]);
  // Latest composer values for the active session (resource protection probe
  // is created once; it must not read a stale render closure).
  const latestDraftRef = useRef<{
    input: string; attachments: Attachment[]; files?: FileAttachment[];
  }>({ input, attachments, files: fileAttachments });
  latestDraftRef.current = { input, attachments, files: fileAttachments };
  // Socket-instance generation + resource epoch (07E): a late callback from an
  // old socket / timer / history request can never touch a successor.
  const socketGenRef = useRef<Record<string, number>>({});
  const resourceEpochRef = useRef<Record<string, number>>({});
  const readControllersRef = useRef<Record<string, Set<AbortController>>>({});
  const resourcesRef = useRef<SessionResourceManager | null>(null);
  const activitySnapshotRef = useRef<{ running: Set<string>; waiting: Set<string> }>({ running: new Set(), waiting: new Set() });
  const coldActivity = useRef(new Set<string>());

  const displayedRunsRef = useRef({ source: EMPTY_RUNS, snapshot: EMPTY_RUNS });

  const runningTasks = useRef<Set<string>>();
  const memoryProtections = (sid: string): MemoryProtection[] => {
    const current = sid === curSessionIdRef.current;
    const cached = draftCacheRef.current[sid];
    const pendingUpload = Boolean(cached?.pendingDocs?.length || cached?.pendingPaths?.length ||
      (current && (pendingDocsRef.current.length || pendingPathsRef.current.length)));
    const out = protectedContent(storeRef.current[sid] ?? [], current ? latestDraftRef.current : cached,
      pendingUpload, steerQ.itemsFor(sid).length > 0, runningTasks.current);
    if (liveBySessionRef.current[sid] || busyBySessionRef.current[sid] ||
        serverRunningRef.current[sid] || compactionRef.current[sid]) out.push("live");
    if (permsRef.current[sid] || proposeRef.current[sid]) out.push("approval");
    return out;
  };
  const connectionProtected = (sid: string): boolean => {
    const snapshot = activitySnapshotRef.current;
    if (snapshot.running.has(sid) || snapshot.waiting.has(sid)) return true;
    if (busyBySessionRef.current[sid] || serverRunningRef.current[sid] ||
        liveBySessionRef.current[sid] || compactionRef.current[sid]) return true;
    if (permsRef.current[sid] || proposeRef.current[sid]) return true;
    if (steerQ.itemsFor(sid).length) return true;
    return (storeRef.current[sid] ?? []).some(row => row.blocks.some(b => pendingInteraction(b, runningTasks.current)));
  };
  if (!resourcesRef.current) {
    const probe: ResourceProbe = {
      sessions: () => currentCtx.current.g.sessions,
      messages: (sid) => storeRef.current[sid] ?? EMPTY_MESSAGES,
      history: (sid) => historyRef.current.get(sid),
      replaceMessages: (sid, rows, reason) => {
        if (reason === "pinned-trim") {
          const page = historyRef.current.get(sid)?.page;
          const first = rows.find(row => row.id !== page?.notice?.id);
          if (page && first && first.id !== page.coverage) {
            // The tail cursor points at the first of the last 40 turns. An
            // older anchor needs an identity-only cursor (server replaces).
            page.coverage = first.id;
            page.before = page.tail?.slice(0, page.tail.lastIndexOf(":")) === first.id
              ? page.tail : `${first.id}:trimmed`;
          }
          storeRef.current[sid] = rows;
        } else if (reason === "lru-evict" || reason === "purge") {
          delete storeRef.current[sid];
          delete runsBySessionRef.current[sid];
          historyRef.current.delete(sid);
        } else {
          storeRef.current[sid] = rows;
        }
        if (curSessionIdRef.current === sid) syncDisplay(sid);
      },
      memoryProtections,
      connectionProtected,
      openSocket: (sid) => {
        openSessionSocketNow(sid);
        const socket = socketsRef.current[sid];
        return waitForSocketOpen(sid).then(ready => {
          if (!ready && socket && socketsRef.current[sid] === socket && socket.readyState === WebSocket.CONNECTING) {
            socket.close();
          }
        });
      },
      sleepSocket: (sid) => closeSessionSocketForSleep(sid),
      abortPending: (sid) => {
        for (const controller of readControllersRef.current[sid] ?? []) controller.abort();
        delete readControllersRef.current[sid];
        const state = historyRef.current.get(sid);
        if (state && !state.page && state.initial?.kind === "loading") historyRef.current.delete(sid);
        else if (state) {
          state.pending = undefined;
          delete state.refresh;
        }
        resourceEpochRef.current[sid] = (resourceEpochRef.current[sid] ?? 0) + 1;
      },
      warmHistory: (sid) => warmSessionHistory(sid),
      isSocketOpen: (sid) => socketsRef.current[sid]?.readyState === WebSocket.OPEN,
      purgeSession: (sid) => purgeSessionResources(sid),
    };
    resourcesRef.current = new SessionResourceManager(probe);
  }
  const resources = resourcesRef.current;
  useEffect(() => {
    const target = window as Window & { __ginnoResources?: { snapshot: () => unknown } };
    const diagnostics = { snapshot: () => resources.snapshot() };
    target.__ginnoResources = diagnostics;
    return () => { if (target.__ginnoResources === diagnostics) delete target.__ginnoResources; };
  }, [resources]);

  // The scheduler commits only the currently displayed session.
  const commitDisplay = (sid: string) => {
    const lid = liveBySessionRef.current[sid] ?? null;
    // Message reducers replace arrays and changed rows, so React can reuse the source.
    const history = historyRef.current.get(sid);
    setTranscript(sid, storeRef.current[sid] ?? EMPTY_MESSAGES,
      history?.page ? history.tailStatus ?? HISTORY_READY : history?.initial ?? HISTORY_LOADING);
    const runs = runsBySessionRef.current[sid] ?? EMPTY_RUNS;
    const previous = displayedRunsRef.current;
    // Run handlers replace the list for structural edits, but update activity timestamps in place.
    if (runs !== previous.source || runs.some((run, i) => run.updated !== previous.snapshot[i]?.updated)) {
      const snapshot = runs.map((run) => ({ ...run }));
      displayedRunsRef.current = { source: runs, snapshot };
      setRuns(snapshot);
    }
    setLiveId(lid);
    liveIdRef.current = lid;
    setWsStatus(statusRef.current[sid] ?? "connecting");
    setPermission(permsRef.current[sid] ?? null);
    setPropose(proposeRef.current[sid] ?? null);
    setStreamAgent(streamAgentRef.current[sid] ?? null);
    setServerRunning(!!serverRunningRef.current[sid]);
    const activity = compactionRef.current[sid];
    setCompaction((previous) => {
      if (!activity) return null;
      if (previous?.sessionId === sid && previous.activity === activity) return previous;
      return { sessionId: sid, activity };
    });
    // The steer queue is no longer mirrored here — useSteerQueue re-renders the
    // component itself when the queue changes, and `steerItems` reads it live.
  };

  // Socket callbacks keep this scheduler across renders and observe the current session via ref.
  const [display] = useState(() => createDisplayScheduler(() => curSessionIdRef.current, commitDisplay));
  const syncDisplay = display.sync;
  useEffect(() => {
    document.addEventListener("visibilitychange", display.flush);
    return () => {
      document.removeEventListener("visibilitychange", display.flush);
      display.cancel();
    };
  }, [display]);

  // 子模块共用的 ctx：每 render 组装一次，闭包语义与拆分前逐 render 重建一致。
  const ctx: EngineCtx = {
    g, steerQ, session, onUsageChange, onContextChange, permission, propose,
    input, attachments, fileAttachments, target,
    setTranscript, setRuns, setLiveId, setWsStatus, setPermission, setPropose,
    setStreamAgent, setServerRunning, setCompaction, setInput, setAttachments, setTarget, setMenu,
    setFileAttachments, setComposerHint, setProposeResult, setModBands, setModAsks,
    connectRef, textareaRef, sumPendingRef,
    pinToBottom, uploadOneDoc, attachOne, attemptSend, onSessionMissing, recomputeMenu, finishSynthesisWait,
    i18nRef,
    liveIdRef, activeSidRef, socketReadyRef, prevSlotRef, curSessionIdRef,
    storeRef, historyRef, liveBySessionRef, socketsRef, statusRef, permsRef, proposeRef,
    resourceEpochRef, readControllersRef, noteHistoryCommitted: (sid) => resources.noteHistoryCommitted(sid),
    busyBySessionRef, hintTimerRef, serverRunningRef, compactionRef, streamAgentRef,
    orphanStreamRef, adoptedTurnRef, retryNoticeRef, seenTurnStartRef, pingTimerRef, watchTimerRef,
    reconcileTimerRef, reconnTimerRef, lastSeenRef, ioSeqRef, probeSeqRef,
    sendSeqRef, draftCacheRef, mentionsRef, runsBySessionRef,
    pendingDocsRef, pendingPathsRef,
    syncDisplay,
  };

  // Only verified swaps get an inline receipt in their originating session.
  // The app's dev-swap panel handles failure and rollback details.
  const appendDevSwapResult = () => {
    const run = getDevSwapRun();
    if (!run || run.state !== "ok") return;
    const sid = run.sid;
    if (!sid || sid !== curSessionIdRef.current) return;
    if (!(storeRef.current[sid]?.length)) return;
    if (!markDevSwapResultDelivered(run.run_id)) return;
    const elapsedS =
      typeof run.startedAt === "number" && typeof run.ts === "number"
        ? Math.max(0, Math.round(run.ts - run.startedAt))
        : null;
    storeRef.current[sid] = [
      ...(storeRef.current[sid] ?? []),
      {
        id: `devswap-${run.run_id}`,
        role: "system" as const,
        blocks: [
          {
            kind: "devswap_result" as const,
            runId: run.run_id,
            elapsedS,
          },
        ],
        ts: Math.floor(Date.now() / 1000),
      },
    ];
    syncDisplay(sid);
  };

  // 挂一次即可：回调只读 refs（curSessionIdRef/storeRef）+ 稳定 setter，
  // 闭包语义与 connectSession 系同款。
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => subscribeDevSwap(() => appendDevSwapResult()), []);

  // 运行中的委托回放页（P1 实时流前端侧）：后端 bg 每 3s 节流回填部分转录，
  // 这里同步轮询 history 替换消息——回放内容随委托进度"长"出来，终态即停。
  const delegationReplayLive =
    session?.type === "delegation" && session?.stop_reason === "running";
  useEffect(() => {
    if (!delegationReplayLive || !session?.id) return;
    let alive = true;
    const tick = async () => {
      try {
        if (historyRef.current.get(session.id)?.page === undefined) return;
        await readHistory(ctx, session.id, "latest", (mapped) => {
          if (!alive) return;
          // The poll and socket both publish from the session store.
          storeRef.current[session.id] = mapped;
          syncDisplay(session.id);
          pinToBottom();
        });
      } catch {
        /* 轮询失败静默——下一轮再试 */
      }
    };
    const iv = setInterval(tick, 3000);
    return () => {
      alive = false;
      clearInterval(iv);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [delegationReplayLive, session?.id]);
  // 终态补一拍:轮询随 stop_reason 翻转立即停止,而终态 finalize(完整转录+
  // 结果注记)恰在最后一次轮询之后落盘——不补拉,回放会冻结在倒数第二个
  // 快照上;同时覆盖"结束后切走再切回"的入口(store 非空不再走初始加载,
  // 由这里刷新到最终内容)。
  useEffect(() => {
    if (delegationReplayLive || session?.type !== "delegation" || !session?.id)
      return;
    const sid = session.id;
    let alive = true;
    if (!historyRef.current.get(sid)?.page) return;
    readHistory(ctx, sid, "latest", (mapped) => {
        if (!alive) return;
        storeRef.current[sid] = mapped;
        syncDisplay(sid);
        pinToBottom();
      })
      .catch(() => {
        /* 补拍失败静默——终态内容不随轮询自愈,这里也别打扰 */
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [delegationReplayLive, session?.id, session?.type, session?.stop_reason]);

  const warmStartedRef = useRef(false);
  useEffect(() => {
    resources.resume();
    return () => {
      warmStartedRef.current = false;
      resources.destroy();
    };
  }, [resources]);

  function detachSocket(sock: WebSocket | undefined) {
    if (!sock) return;
    sock.onopen = null;
    sock.onmessage = null;
    sock.onerror = null;
    sock.onclose = null;
    try { sock.close(); } catch { /* already closed */ }
  }

  function clearSessionTimers(sid: string) {
    if (pingTimerRef.current[sid]) { clearInterval(pingTimerRef.current[sid]!); pingTimerRef.current[sid] = null; }
    if (watchTimerRef.current[sid]) { clearInterval(watchTimerRef.current[sid]!); watchTimerRef.current[sid] = null; }
    if (reconcileTimerRef.current[sid]) { clearTimeout(reconcileTimerRef.current[sid]!); reconcileTimerRef.current[sid] = null; }
    if (reconnTimerRef.current[sid]) { clearTimeout(reconnTimerRef.current[sid]!); reconnTimerRef.current[sid] = null; }
  }

  /** Active sleep (07C): close the socket without scheduling a reconnect and
   *  drop every timer / pending readiness promise / listener it owned. */
  function closeSessionSocketForSleep(sid: string) {
    socketGenRef.current[sid] = (socketGenRef.current[sid] ?? 0) + 1;
    clearSessionTimers(sid);
    const ready = socketReadyRef.current[sid];
    if (ready) {
      ready.reject(new Error("socket asleep"));
      delete socketReadyRef.current[sid];
    }
    const sock = socketsRef.current[sid];
    delete socketsRef.current[sid];
    detachSocket(sock);
    if (!missingSessionsRef.current.has(sid)) {
      statusRef.current[sid] = "offline";
      if (curSessionIdRef.current === sid) syncDisplay(sid);
    }
  }

  /** Delete cleanup: release every frontend trace of the session (never persisted data). */
  function purgeSessionResources(sid: string) {
    socketGenRef.current[sid] = (socketGenRef.current[sid] ?? 0) + 1;
    clearSessionTimers(sid);
    const ready = socketReadyRef.current[sid];
    if (ready) ready.reject(new Error("session deleted"));
    delete socketReadyRef.current[sid];
    const sock = socketsRef.current[sid];
    delete socketsRef.current[sid];
    detachSocket(sock);
    btwClearSession(sid);
    delete storeRef.current[sid];
    historyRef.current.delete(sid);
    delete liveBySessionRef.current[sid];
    delete statusRef.current[sid];
    delete permsRef.current[sid];
    delete proposeRef.current[sid];
    delete busyBySessionRef.current[sid];
    delete streamAgentRef.current[sid];
    delete serverRunningRef.current[sid];
    delete compactionRef.current[sid];
    coldActivity.current.delete(sid);
    delete runsBySessionRef.current[sid];
    delete mentionsRef.current[sid];
    delete lastSeenRef.current[sid];
    delete probeSeqRef.current[sid];
    delete sendSeqRef.current[sid];
    delete orphanStreamRef.current[sid];
    delete adoptedTurnRef.current[sid];
    delete retryNoticeRef.current[sid];
    delete seenTurnStartRef.current[sid];
    delete draftCacheRef.current[sid];
    missingSessionsRef.current.delete(sid);
    saveTabText(sid, "");
    clearSteerQueue(sid);
    if (curSessionIdRef.current === sid) syncDisplay(sid);
  }

  // ─── 07A–07F resource policy wiring ─────────────────────────────────────
  const finished = useRef(new Map<string, number>());
  const sessionId = session?.id;
  useEffect(() => {
    const startup = !warmStartedRef.current && g.sessions.length > 0;
    const sessions = session && !g.sessions.some(s => s.id === session.id) ? [...g.sessions, session] : g.sessions;
    const changed = sessions.filter(s => s.last_finished && s.last_finished > (finished.current.get(s.id) ?? Infinity));
    finished.current = new Map(sessions.map(s => [s.id, s.last_finished ?? 0]));
    resources.onSessionsChanged(sessions);
    if (startup) {
      warmStartedRef.current = true;
      resources.warmStart(sessionId ?? null);
    }
    for (const { id } of changed) {
      // A live socket only proves connectivity now. Focus/reconnect can reveal
      // a completion that neither this socket nor the activity channel saw.
      if (historyRef.current.has(id) && !liveBySessionRef.current[id] &&
          !busyBySessionRef.current[id] && !serverRunningRef.current[id]) refreshSessionHistory(id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [g.sessions, sessionId, resources]);

  // 会话历史操作（实现见 ./engine/sessionHistory.ts）。
  const {
    loadInitialHistory, confirmBackgroundRows, refreshSessionHistory, revalidateVisibleHistory, warmSessionHistory, retryInitialHistory, retryTailHistory,
  } = createSessionHistoryOps({
    ctx, missingSessionsRef, resourcesRef, resources, appendDevSwapResult, dropAbsorbedSteers,
    getCurrentCtx: () => currentCtx.current,
  });

  // Socket and activity events can both be absent for an entire turn. A
  // cached session must not wait for a later turn to discover that gap.
  // Run before useSessionDraftSwitch starts a new cold read for this session.
  useEffect(() => {
    if (!sessionId || session?.type === "delegation") return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      if (document.visibilityState === "hidden" || timer !== undefined) return;
      const page = historyRef.current.get(sessionId)?.page;
      timer = setTimeout(() => {
        timer = undefined;
        // A reconnect or activity hint may already have committed a fresh page.
        if (document.visibilityState !== "hidden" && historyRef.current.get(sessionId)?.page === page) {
          revalidateVisibleHistory(sessionId);
        }
      }, 120);
    };
    if (historyRef.current.get(sessionId)?.page) schedule();
    window.addEventListener("focus", schedule);
    window.addEventListener("online", schedule);
    document.addEventListener("visibilitychange", schedule);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("focus", schedule);
      window.removeEventListener("online", schedule);
      document.removeEventListener("visibilitychange", schedule);
    };
    // State is read through session-scoped refs, never a captured transcript.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, session?.type]);

  // 全局活动通道（实现见 ./engine/activityChannel.ts）。
  useActivityChannel({
    ctx, resources, coldActivity, activitySnapshotRef, runningTasks, refreshSessionHistory,
    getCurrentCtx: () => currentCtx.current,
  });

  // Open (or reuse) a per-session WebSocket（实现见 ./engine/socketOpen.ts）。
  const openSessionSocketNow = createOpenSessionSocketNow({
    ctx, missingSessionsRef, resourcesRef, socketGenRef, coldActivity,
    handle, abandonLiveTurn, armSocketReady, confirmBackgroundRows, refreshSessionHistory, showComposerHint,
    clearSessionTimers, getCurrentCtx: () => currentCtx.current,
  });

  function connectSession(sid: string) {
    resources.userAwake(sid);
    openSessionSocketNow(sid);
  }

  function cycleSessionSocket(sid: string) {
    socketGenRef.current[sid] = (socketGenRef.current[sid] ?? 0) + 1;
    clearSessionTimers(sid);
    const old = socketsRef.current[sid];
    delete socketsRef.current[sid];
    detachSocket(old);
    connectSession(sid);
  }


  // 会话切换编排（实现见 ./engine/sessionSwitch.ts）：草稿槽保存/恢复、连接、
  // 历史加载与显示态同步。
  const { draftSlot, tabDraftId } = useSessionDraftSwitch({
    ctx, draftCacheRef, display, displayedRunsRef, resources, confirmBackgroundRows,
    connectSession, loadInitialHistory, appendDevSwapResult, EMPTY_MESSAGES, EMPTY_RUNS,
  });

  /** Transient, visible feedback in the composer (never a silent no-op). */
  function showComposerHint(msg: string) {
    setComposerHint(msg);
    if (hintTimerRef.current) clearTimeout(hintTimerRef.current);
    hintTimerRef.current = setTimeout(() => setComposerHint(null), 4000);
  }

  // Pane 的 press 回发沿本 hook 的 session socket(§7.4):注册进 paneBus,
  // 右栏 ModPaneHost 不需要自己的连接。挂载一次即可——sender 是稳定闭包,
  // 经 socketsRef 间接取当前 socket。实现每 render 重建（函数声明），故经
  // ref 存最新值：直接补依赖会让 effect 每次 render 重注册；而实现只读
  // socketsRef，新旧闭包行为一致。
  const sendModUiPressRef = useRef(sendModUiPress);
  sendModUiPressRef.current = sendModUiPress;
  useEffect(() => {
    registerModPanePressSender((sid, generation, actionId, value) =>
      sendModUiPressRef.current(sid, generation, actionId, value));
  }, []);

  // ─── 子模块包装（engine/*）：名字与签名保持拆分前原样，实现见各子模块 ──────
  const mapHistory = useCallback((res: Parameters<typeof mapHistoryImpl>[1]): ChatMsg[] => {
    return mapHistoryImpl(currentCtx.current, res);
  }, []);
  function armSocketReady(sid: string) {
    armSocketReadyImpl(ctx, sid);
  }
  function waitForSocketOpen(sid: string, timeoutMs?: number): Promise<boolean> {
    return waitForSocketOpenImpl(ctx, sid, timeoutMs);
  }
  function abandonLiveTurn(sid: string) {
    abandonLiveTurnImpl(ctx, sid);
  }
  function reconcileTurnFromHistory(sid: string) {
    reconcileTurnFromHistoryImpl(ctx, sid);
  }
  function markDelivered(sid: string) {
    markDeliveredImpl(ctx, sid);
  }
  function adoptOrphanStream(sid: string) {
    adoptOrphanStreamImpl(ctx, sid);
  }
  function ensureLive(sid: string, evTurn?: string): string {
    return ensureLiveImpl(ctx, sid, evTurn);
  }
  function mutateLive(sid: string, ev: { event: string; [k: string]: unknown }) {
    mutateLiveImpl(ctx, sid, ev);
  }
  function handle(sid: string, ev: { event: string; [k: string]: unknown }) {
    handleImpl(ctx, sid, ev, display.defer);
  }
  function liveTurnIdFor(sid: string): string {
    return liveTurnIdForImpl(ctx, sid);
  }
  function dropSteer(sid: string, steerId: string) {
    dropSteerImpl(ctx, sid, steerId);
  }
  function enqueueSteer(
    sid: string,
    text: string,
    agentId: string | null,
    images: Attachment[] = [],
    files: FileAttachment[] = [],
  ) {
    enqueueSteerImpl(ctx, sid, text, agentId, images, files);
  }
  function steerFrameSender(sid: string): (frame: unknown) => void {
    return steerFrameSenderImpl(ctx, sid);
  }
  function requeueSteersOnResume(sid: string) {
    requeueSteersOnResumeImpl(ctx, sid);
  }
  function recallSteers(sid: string) {
    recallSteersImpl(ctx, sid);
  }
  function flushSteerQueue(sid: string) {
    flushSteerQueueImpl(ctx, sid);
  }
  function dropAbsorbedSteers(sid: string, mapped: ChatMsg[]) {
    dropAbsorbedSteersImpl(ctx, sid, mapped);
  }
  function retryFailed(msgId: string) {
    retryFailedImpl(ctx, msgId);
  }
  function editResend(msgId: string) {
    editResendImpl(ctx, msgId);
  }
  function dismissFailed(msgId: string) {
    dismissFailedImpl(ctx, msgId);
  }
  function retryError(msgId: string) {
    retryErrorImpl(ctx, msgId);
  }
  function retryFromCheckpoint(msgId: string) {
    retryFromCheckpointImpl(ctx, msgId);
  }
  function respond(decision: "allow" | "deny", expected?: CodeModeApprovalTarget) {
    respondImpl(ctx, decision, expected);
  }
  function stopTurn() {
    stopTurnImpl(ctx);
  }
  function respondPropose(decision: "allow" | "deny") {
    respondProposeImpl(ctx, decision);
  }
  function answerQuestion(id: string, answer: string, optionIndex: number | null, skip: boolean, qid?: string,
    redirect?: { text: string; agentId: string | null }) {
    return answerQuestionImpl(ctx, id, answer, optionIndex, skip, qid, redirect);
  }
  function decideSubagentPlan(
    planId: string,
    decision: "confirm" | "cancel",
    subtasks?: import("@/lib/types").SubagentPlanSubtask[],
  ) {
    decideSubagentPlanImpl(ctx, planId, decision, subtasks);
  }
  function sendBtw(sid: string, text: string): string | null {
    return sendBtwImpl(ctx, sid, text);
  }
  function cancelBtw(sid: string, btwId: string) {
    cancelBtwImpl(ctx, sid, btwId);
  }
  function sendModUiPress(sid: string, generation: number, actionId: string, value?: string) {
    sendModUiPressImpl(ctx, sid, generation, actionId, value);
  }
  function sendModUiAnswer(sid: string, id: string, value: string) {
    sendModUiAnswerImpl(ctx, sid, id, value);
  }

  const currentCtx = useRef(ctx);
  currentCtx.current = ctx;
  const loadHistory = useCallback((sid: string, target?: string, options?: HistoryReadOptions) => {
    const engine = currentCtx.current;
    return readHistory(engine, sid, target ? "target" : "older", (rows, live) => {
      engine.storeRef.current[sid] = appendLiveHistory(rows, live);
      engine.syncDisplay(sid);
    }, target, options);
  }, []);
  // The checking label is deliberately delayed. Never acknowledge a cached
  // reply while a silent tail request is still in flight.
  const canConfirmReading = useCallback((sid: string) => {
    const state = historyRef.current.get(sid);
    return curSessionIdRef.current === sid && !!state?.page && !state.refresh &&
      (!state.tailStatus || state.tailStatus.tail === "recovered");
  }, []);
  const historyPage = session?.id ? historyRef.current.get(session.id)?.page : undefined;
  const hasOlderHistory = Boolean(historyPage?.before);
  const historyRevision = historyPage?.revision;

  return {
    // refs
    liveIdRef, activeSidRef, socketReadyRef, prevSlotRef, curSessionIdRef,
    storeRef, liveBySessionRef, socketsRef, statusRef, permsRef, proposeRef,
    busyBySessionRef, hintTimerRef, serverRunningRef, compactionRef, streamAgentRef,
    orphanStreamRef, seenTurnStartRef, pingTimerRef, watchTimerRef,
    reconcileTimerRef, reconnTimerRef, lastSeenRef, ioSeqRef, probeSeqRef,
    sendSeqRef, draftCacheRef, mentionsRef, runsBySessionRef,
    pendingDocsRef, pendingPathsRef, missingSessionsRef,
    // functions
    syncDisplay, armSocketReady, waitForSocketOpen, abandonLiveTurn, mapHistory,
    reconcileTurnFromHistory, connectSession, cycleSessionSocket, markDelivered,
    adoptOrphanStream, ensureLive, mutateLive, handle, liveTurnIdFor, dropSteer,
    showComposerHint, enqueueSteer, steerFrameSender, requeueSteersOnResume,
    recallSteers, flushSteerQueue, dropAbsorbedSteers,
    respond, stopTurn, respondPropose, answerQuestion, decideSubagentPlan,
    retryFailed, editResend, dismissFailed, retryError, retryFromCheckpoint,
    sendModUiPress, sendModUiAnswer, sendBtw, cancelBtw,
    loadHistory, retryInitialHistory, retryTailHistory, hasOlderHistory, historyRevision, canConfirmReading,
  };
}
