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
import {
  listLastwordsPending,
  listRunning,
  openSessionSocket,
  openSocket,
  wsActivityUrl,
} from "@/lib/runtime";
import { pendingInteraction, protectedContent, SessionResourceManager, type MemoryProtection, type ResourceProbe } from "@/lib/sessionResources";
import { pushNotice } from "@/lib/notice";
import { useGinno } from "@/lib/store";
import { useSteerQueue } from "@/lib/steerQueue";
import { FIND_HISTORY_CHANGED } from "@/lib/sessionFindCache";
import { SESSION_ACTIVITY_CHANGED } from "@/lib/sessionActivity";
import { trackReasoningSummaries } from "@/lib/reasoningSummaryStream";
import { pruneMentions, type ResolvedMention } from "@/components/chat/commandMenu";
import { useEventI18nText, type Block } from "@/components/chat/blocks";
import { registerModPanePressSender } from "@/components/chat/mod/paneBus";
import { resyncDevSwapRun } from "@/lib/devswap/bus";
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
  closePendingBlocks,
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
  appendLiveHistory, mergeLiveTurn, mergeSettledHistory, historyFailure, HISTORY_LOADING, HISTORY_READY, readHistory,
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
import { btwClearSession } from "./btwStore";
import { cancelBtw as cancelBtwImpl, sendBtw as sendBtwImpl } from "./engine/btwActions";

const SESSION_ACTIVITY_EVENTS = new Set([
  "turn.state", "turn.start", "turn.stopped", "message.end", "error",
  "user.question", "permission.request", "version.propose",
  "goal.updated", "goal.cleared", "goal.archived",
]);

export interface EngineDeps {
  g: ReturnType<typeof useGinno>;
  steerQ: ReturnType<typeof useSteerQueue>;
  session: SessionMeta | null;
  onUsageChange?: (u: SessionUsage) => void;
  onContextChange?: (c: ContextState) => void;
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

// Limit persistence to the current tab and existing personal session. No attachment
// bytes, directory grants, or routing targets go into web storage.
function saveTabText(id: string, text: string) {
  try {
    const key = `ginno.unsent.v1:${id}`;
    if (text) sessionStorage.setItem(key, text);
    else sessionStorage.removeItem(key);
  } catch { /* Quota or storage disabled: in-memory drafts still work. */ }
}

function readTabText(id: string): string {
  try { return sessionStorage.getItem(`ginno.unsent.v1:${id}`) ?? ""; }
  catch { return ""; }
}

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
    g, steerQ, session, onUsageChange, onContextChange, propose,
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
        else if (state) state.pending = undefined;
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
      history?.page ? HISTORY_READY : history?.initial ?? HISTORY_LOADING);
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
    g, steerQ, session, onUsageChange, onContextChange, propose,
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
      if (historyRef.current.get(id)?.page && resources.isAsleep(id)) refreshSessionHistory(id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [g.sessions, sessionId, resources]);

  // Single lightweight global activity channel: reaches dormant sessions even
  // when they have no per-session socket. Durable fallback: /api/running poll.
  useEffect(() => {
    let alive = true;
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;
    let hadOpened = false;
    const socketOpen = (sid: string) => socketsRef.current[sid]?.readyState === WebSocket.OPEN;

    const announceSettled = (sid: string, hintId: string) => {
      if (sid === activeSidRef.current) return;
      ctx.g.markSessionUnread(sid);
      pushNotice("info", i18nRef.current.tr("notify.replyCompleted"), {
        dedupeKey: `session-activity:${sid}:${hintId}`,
        actionMeta: { kind: "session", id: sid },
      });
    };

    const handleHint = (msg: {
      event?: string; frame_session?: string; activity_event?: string;
      hint_id?: string; turn_id?: string; status?: string;
    }) => {
      if (!alive || msg.event !== "session.activity.hint") return;
      const sid = msg.frame_session;
      const kind = msg.activity_event ?? "";
      if (!sid || resources.isPurged(sid)) return;
      if (!resources.hasSession(sid)) {
        // A session created by another client can precede its list entry.
        void currentCtx.current.g.reloadSessions();
        return;
      }
      const terminal = ["session.settled", "message.end", "turn.stopped", "error", "linked.done", "task.finished"].includes(kind) ||
        (kind === "subagent.status" && (msg.status === "done" || msg.status === "failed"));
      if (socketOpen(sid) && !coldActivity.current.has(sid)) return;
      if (!terminal) coldActivity.current.add(sid);
      if (!socketOpen(sid)) resources.requestWake(sid, { connection: true, history: !terminal });
      if (terminal) {
        coldActivity.current.delete(sid);
        refreshSessionHistory(sid);
        announceSettled(sid, msg.turn_id ?? msg.hint_id ?? kind);
      } else if (["permission.request", "user.question", "version.propose", "worker.pending_questions"].includes(kind)) {
        ctx.g.markSessionUnread(sid);
        window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
      }
    };

    let polling = false;
    const reconcileRunning = async () => {
      if (polling) return;
      polling = true;
      try {
        const r = await listRunning();
        if (!alive || r.ok === false || !Array.isArray(r.sessions)) return;
        if (Array.isArray(r.tasks)) runningTasks.current = new Set(r.tasks.map(t => t.id));
        const running = new Set([...r.sessions.map(x => x.id), ...(r.compacting ?? [])]);
        const waiting = new Set((r.waiting ?? []).map(x => x.id));
        const prev = activitySnapshotRef.current;
        activitySnapshotRef.current = { running, waiting };
        for (const sid of new Set([...running, ...waiting])) {
          if (resources.isPurged(sid) || !resources.hasSession(sid)) continue;
          if (!socketOpen(sid) && (resources.isAsleep(sid) || (!prev.running.has(sid) && !prev.waiting.has(sid)))) {
            coldActivity.current.add(sid);
            resources.requestWake(sid, { connection: true, history: true });
          }
        }
        for (const sid of new Set([...prev.running, ...prev.waiting])) {
          if (running.has(sid) || waiting.has(sid) || resources.isPurged(sid) || !resources.hasSession(sid)) continue;
          if (coldActivity.current.delete(sid) || !socketOpen(sid)) {
            refreshSessionHistory(sid);
            announceSettled(sid, `poll-${Date.now()}`);
          }
          resources.noteActivity(sid);
        }
      } catch { /* retry on the next poll */ }
      finally { polling = false; }
    };

    const open = () => {
      try {
        ws = openSocket(wsActivityUrl());
        ws.onopen = () => {
          if (!alive) return;
          if (hadOpened) {
            resources.onTransportReset();
            void currentCtx.current.g.reloadSessions();
          }
          hadOpened = true;
          void reconcileRunning();
        };
        ws.onmessage = (e) => {
          try { handleHint(JSON.parse(e.data)); } catch { /* ignore malformed */ }
        };
        ws.onclose = () => {
          if (!alive) return;
          retry = setTimeout(open, 2000);
        };
        ws.onerror = () => { try { ws?.close(); } catch { /* ignore */ } };
      } catch { retry = setTimeout(open, 2000); }
    };
    open();
    const poll = setInterval(() => { resources.checkIdle(); void reconcileRunning(); }, 10000);
    const onActivity = () => { void reconcileRunning(); };
    window.addEventListener(SESSION_ACTIVITY_CHANGED, onActivity);
    return () => {
      alive = false;
      clearInterval(poll);
      if (retry) clearTimeout(retry);
      window.removeEventListener(SESSION_ACTIVITY_CHANGED, onActivity);
      if (ws) { ws.onclose = null; try { ws.close(); } catch { /* ignore */ } }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resources]);

  // Open (or reuse) a per-session WebSocket. Sockets stay open when the user
  // switches sessions while the session is protected; ordinary idle sessions
  // are actively slept by the resource manager after 60s.
  function openSessionSocketNow(sid: string) {
    if (missingSessionsRef.current.has(sid) || resourcesRef.current?.isPurged(sid)) return;
    const existing = socketsRef.current[sid];
    if (existing && (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING)) return;
    if (reconnTimerRef.current[sid]) { clearTimeout(reconnTimerRef.current[sid]!); reconnTimerRef.current[sid] = null; }
    const generation = (socketGenRef.current[sid] = (socketGenRef.current[sid] ?? 0) + 1);
    statusRef.current[sid] = "connecting";
    syncDisplay(sid);
    const sock = openSessionSocket(sid);
    const acceptSummaryFrame = trackReasoningSummaries((frame) => sock.send(JSON.stringify(frame)));
    socketsRef.current[sid] = sock;
    // socket-ready promise: lazy creation (home → first send) must be able to
    // await the socket instead of racing it into a "连接未就绪" failed bubble.
    armSocketReady(sid);
    sock.onopen = () => {
      if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
      socketReadyRef.current[sid]?.resolve();
      g.setConnected(true);
      statusRef.current[sid] = "live";
      resourcesRef.current?.noteSocketConnected(sid);
      if (lastSeenRef.current[sid]) void g.reloadProviders();
      lastSeenRef.current[sid] = Date.now();
      try {
        probeSeqRef.current[sid] = ++ioSeqRef.current;
        sock.send(JSON.stringify({ type: "turn_state", include_context_activity: true }));
      } catch { /* ignore */ }
      void resyncDevSwapRun();
      void (async () => {
        try {
          const r = await listLastwordsPending();
          if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
          for (const it of r?.pending ?? []) {
            if (!it?.session_id) continue;
            handle(sid, { event: "runtime.lastwords_pending", ...it });
          }
          for (const receipt of r?.recent ?? []) {
            handle(sid, { event: "runtime.lastwords_status", ...receipt });
          }
        } catch {
          /* 拉取失败不拦连接：真实广播若到达仍能弹卡 */
        }
      })();
      if (liveBySessionRef.current[sid] || busyBySessionRef.current[sid]) {
        if (reconcileTimerRef.current[sid]) clearTimeout(reconcileTimerRef.current[sid]!);
        reconcileTimerRef.current[sid] = setTimeout(() => {
          if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
          reconcileTimerRef.current[sid] = null;
          if (liveBySessionRef.current[sid]) abandonLiveTurn(sid);
        }, 6000);
      }
      syncDisplay(sid);
      if (pingTimerRef.current[sid]) { clearInterval(pingTimerRef.current[sid]!); pingTimerRef.current[sid] = null; }
      if (watchTimerRef.current[sid]) { clearInterval(watchTimerRef.current[sid]!); watchTimerRef.current[sid] = null; }
      pingTimerRef.current[sid] = setInterval(() => {
        if (socketGenRef.current[sid] !== generation) return;
        const s = socketsRef.current[sid];
        if (s?.readyState === WebSocket.OPEN) {
          try { s.send(JSON.stringify({ type: "ping" })); } catch { /* ignore */ }
        }
      }, 20000);
      watchTimerRef.current[sid] = setInterval(() => {
        if (socketGenRef.current[sid] !== generation) return;
        if (Date.now() - (lastSeenRef.current[sid] ?? Date.now()) > 45000) {
          try { socketsRef.current[sid]?.close(); } catch { /* ignore */ }
        }
        if (liveBySessionRef.current[sid] || busyBySessionRef.current[sid] || compactionRef.current[sid]) {
          const s = socketsRef.current[sid];
          if (s?.readyState === WebSocket.OPEN) {
            try {
              probeSeqRef.current[sid] = ++ioSeqRef.current;
              s.send(JSON.stringify({ type: "turn_state", include_reasoning_summaries: false,
                include_context_activity: !!compactionRef.current[sid] }));
            } catch { /* ignore */ }
          }
        }
      }, 10000);
    };
    sock.onmessage = (e) => {
      if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
      if (resourcesRef.current?.isPurged(sid)) return;
      lastSeenRef.current[sid] = Date.now();
      try {
        const ev = JSON.parse(e.data) as {
          event: string; frame_session?: string; stage?: string; code?: string; turn_id?: string;
          compaction_outcome?: string;
        };
        if (ev.frame_session && sid && ev.frame_session !== sid) {
          console.warn(
            `[ginno] dropped cross-session frame event=${ev.event} frame_session=${ev.frame_session} socket_session=${sid}`,
          );
          try {
            sock.send(JSON.stringify({
              type: "client_diag",
              diag_kind: "frame_owner_mismatch",
              detail: { event: ev.event, frame_session: ev.frame_session, socket_session: sid },
            }));
          } catch { /* socket may be closing */ }
          return;
        }
        if (ev.event === "error" && ev.code === "session_not_found" && ev.frame_session === sid) {
          missingSessionsRef.current.add(sid);
          statusRef.current[sid] = "offline";
          if (reconcileTimerRef.current[sid]) clearTimeout(reconcileTimerRef.current[sid]!);
          reconcileTimerRef.current[sid] = null;
          socketReadyRef.current[sid]?.reject(new Error("session not found"));
          permsRef.current[sid] = null;
          proposeRef.current[sid] = null;
          serverRunningRef.current[sid] = false;
          compactionRef.current[sid] = null;
          if (!currentCtx.current.onSessionMissing(sid, sock, ev.turn_id)) {
            const live = liveBySessionRef.current[sid];
            storeRef.current[sid] = (storeRef.current[sid] ?? [])
              .filter((m) => m.id !== live || m.blocks.length > 0)
              .map((m) => m.id === live ? { ...m, blocks: closePendingBlocks(m.blocks) } : m);
            abandonLiveTurn(sid);
            if (curSessionIdRef.current === sid) showComposerHint(i18nRef.current.tr("sendFailed.sessionMissing"));
          }
          sock.close();
          syncDisplay(sid);
          return;
        }
        if (ev.event === "session.activity.changed") {
          window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
          return;
        }
        if (!acceptSummaryFrame(ev)) return;
        const changesHistory = ["message.end", "turn.stopped", "error", "history.cleared",
          "context.microcompacted", "context.compacted"].includes(ev.event) ||
          (ev.event === "notice" && ev.compaction_outcome === "saved");
        const revision = changesHistory ? historyRef.current.get(sid)?.page?.revision : undefined;
        handle(sid, ev);
        if (["message.end", "turn.stopped", "error"].includes(ev.event)) {
          coldActivity.current.delete(sid);
          if (ev.event === "message.end" && curSessionIdRef.current !== sid) confirmBackgroundRows(sid);
        }
        if (SESSION_ACTIVITY_EVENTS.has(ev.event) ||
            (ev.event === "context.compacting" && ev.stage !== "writing") ||
            changesHistory) {
          resourcesRef.current?.noteActivity(sid);
          window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
        }
        if (changesHistory) {
          void Promise.resolve(historyRef.current.get(sid)?.pending).then(() => {
            if (socketGenRef.current[sid] !== generation) return;
            if (historyRef.current.get(sid)?.page?.revision === revision) {
              window.dispatchEvent(new CustomEvent(FIND_HISTORY_CHANGED, { detail: sid }));
            }
          });
        }
      } catch { /* ignore */ }
    };
    sock.onerror = () => {
      if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
      socketReadyRef.current[sid]?.reject(new Error("socket error"));
      try { sock.close(); } catch { /* ignore */ }
    };
    sock.onclose = () => {
      // A stale socket's late close must never clear the successor's timers
      // or schedule a duplicate reconnect (07E).
      if (socketGenRef.current[sid] !== generation) return;
      clearSessionTimers(sid);
      if (socketsRef.current[sid] !== sock) return;
      socketReadyRef.current[sid]?.reject(new Error("socket closed"));
      delete socketsRef.current[sid];
      if (missingSessionsRef.current.has(sid)) return;
      const mgr = resourcesRef.current;
      if (!mgr || mgr.isPurged(sid) || mgr.isAsleep(sid)) {
        statusRef.current[sid] = "offline";
        if (curSessionIdRef.current === sid) syncDisplay(sid);
        return;
      }
      statusRef.current[sid] = "reconnecting";
      syncDisplay(sid);
      // Abnormal close only: the manager decides between idle sleep and a
      // batched, exponential-backoff reconnect for necessary sessions.
      mgr.noteDisconnect(sid);
    };
  }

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

  function loadInitialHistory(sid: string) {
    const state = historyRef.current.get(sid) ?? {};
    if (state.page || state.initial?.kind === "loading") return;
    state.initial = HISTORY_LOADING;
    historyRef.current.set(sid, state);
    // Cleanup on session deletion also needs an entry before history arrives.
    storeRef.current[sid] ??= [];
    syncDisplay(sid);
    void readHistory(currentCtx.current, sid, "latest", (mapped, ephemeral) => {
      // A reloaded session rebuilds from the checkpoint: entries whose
      // steer_id is already in history were absorbed (their acks died with
      // the old page), so drop them rather than re-sending (design §3.3).
      dropAbsorbedSteers(sid, mapped);
      // Socket events can arrive before the initial checkpoint. Keep one
      // assistant bubble per matching turn and adopt its persisted message ID.
      const lid = liveBySessionRef.current[sid];
      const liveMsg = lid ? (storeRef.current[sid] ?? []).find((m) => m.id === lid) : null;
      if (liveMsg) {
        const qId = (b: Block) => (b.kind === "question" ? b.id : undefined);
        const liveQIds = new Set(
          liveMsg.blocks.map(qId).filter((x): x is string => !!x)
        );
        const dupe = mapped.find(
          (m) =>
            m.role === "assistant" && (m.id === liveMsg.id ||
            (!!liveMsg.turnId && m.turnId === liveMsg.turnId) ||
            m.blocks.some((b) => qId(b) !== undefined && liveQIds.has(qId(b)!)))
        );
        if (dupe) {
          liveBySessionRef.current[sid] = dupe.id;
          storeRef.current[sid] = appendLiveHistory(
            mapped.map((row) => row === dupe ? mergeLiveTurn(row, liveMsg) : row),
            ephemeral.filter((row) => row.id !== lid),
          );
        } else {
          storeRef.current[sid] = appendLiveHistory(mapped, ephemeral);
        }
      } else {
        storeRef.current[sid] = appendLiveHistory(mapped, ephemeral);
      }
      syncDisplay(sid);
      // store 就绪后补读总线：终态若在切走/重载期间到达，此处补落块。
      appendDevSwapResult();
    }).catch((error: unknown) => {
      if (historyRef.current.get(sid) !== state || state.page) return;
      state.initial = { kind: "failed", error: historyFailure(error) };
      syncDisplay(sid);
    });
  }

  function confirmBackgroundRows(sid: string) {
    if (missingSessionsRef.current.has(sid) || resources.isPurged(sid) || !historyRef.current.get(sid)?.page ||
        liveBySessionRef.current[sid] || busyBySessionRef.current[sid] || serverRunningRef.current[sid]) return;
    if (storeRef.current[sid]?.some(row => !row.history && row.role !== "system" && !row.status && row.turnId)) {
      refreshSessionHistory(sid);
    }
  }

  /** Pull the latest history page for a session that changed while asleep. */
  function refreshSessionHistory(sid: string) {
    const state = historyRef.current.get(sid);
    if (!state?.page) {
      if (state?.initial?.kind !== "loading") loadInitialHistory(sid);
      else {
        const epoch = resourceEpochRef.current[sid];
        void state.pending?.then(() => {
          if (epoch === resourceEpochRef.current[sid] && state.page) refreshSessionHistory(sid);
        });
      }
      return;
    }
    void readHistory(currentCtx.current, sid, "latest", (mapped, live) => {
      storeRef.current[sid] = mergeSettledHistory(mapped, live, liveBySessionRef.current[sid]);
      syncDisplay(sid);
    }).catch(() => { /* next activity hint / poll retries */ });
  }

  /** Background warm-up for a cold session (manager concurrency-limited). */
  function warmSessionHistory(sid: string): Promise<unknown> | void {
    if (missingSessionsRef.current.has(sid) || resourcesRef.current?.isPurged(sid)) return;
    const state = historyRef.current.get(sid);
    if (state?.page || state?.initial?.kind === "loading") return state?.pending;
    loadInitialHistory(sid);
    return historyRef.current.get(sid)?.pending;
  }

  function retryInitialHistory(sid: string) {
    if (curSessionIdRef.current === sid && historyRef.current.get(sid)?.initial?.kind === "failed") {
      loadInitialHistory(sid);
    }
  }

  // When the active session changes: save draft, restore draft, connect socket,
  // load history, and sync display state from refs → React state.
  // 首页草稿槽（agent 方案 P01-01/P02：切换入口不丢未发草稿）：没选人时是
  // 唯一的 HOME_SLOT；侧栏从某人名下进入时是按人隔离的 `draft:<agentId>` 槽，
  // 文本、附件与待挂载目录都随槽走，互不串。
  const draftSlot = session?.id ?? (g.draftAgentId ? draftSlotOf(g.draftAgentId) : HOME_SLOT);
  const tabDraftId = session && (!session.type || session.type === "main") && !session.remote_peer
    ? session.id : null;
  // Run before the slot transition below. During a switch input still belongs
  // to the previous slot, so never write it into the destination session.
  useEffect(() => {
    if (tabDraftId && prevSlotRef.current === tabDraftId) saveTabText(tabDraftId, input);
  }, [tabDraftId, input]);
  useEffect(() => {
    const sid = session?.id ?? null;
    // Draft slots include the landing home so ⌘N → type → open session → ⌘N
    // round-trips keep the text.
    const prevSlot = prevSlotRef.current;
    const nextSlot = draftSlot;

    // Save outgoing draft (before any early return)
    if (prevSlot && prevSlot !== nextSlot) {
      draftCacheRef.current[prevSlot] = {
        input,
        attachments,
        files: fileAttachments,
        mentions: pruneMentions(
          mentionsRef.current[isDraftSlot(prevSlot) ? "" : prevSlot] ?? [],
          input,
        ),
        ...(isDraftSlot(prevSlot) ? { target } : {}),
      };
      // 首页槽 → 另一首页槽：待上传的延迟附件跟着旧草稿回旧槽，不串进另一人的
      // 新草稿（P03-05：从研究员名下新建不带原附件）。落进会话时不在这里存——
      // 它们随用户进入该会话（下方 isDraftSlot(prevSlot) && sid 分支）。
      if (isDraftSlot(nextSlot)) {
        draftCacheRef.current[prevSlot].pendingDocs = pendingDocsRef.current;
        draftCacheRef.current[prevSlot].pendingPaths = pendingPathsRef.current;
        pendingDocsRef.current = [];
        pendingPathsRef.current = [];
      }
      setInput("");
      setAttachments([]);
      setFileAttachments([]); // file chips belong to their session's draft, never leak across
      setTarget(null);
      setMenu(null); // menu is composer-global state; never leak across sessions
      // Deferred home attachments follow the user into the session they land
      // in: start the uploads now so the chips flip to ready instead of
      // blocking sends forever (they can only flush into a real session).
      if (isDraftSlot(prevSlot) && sid) {
        const docs = pendingDocsRef.current;
        pendingDocsRef.current = [];
        const natives = pendingPathsRef.current;
        pendingPathsRef.current = [];
        // The chips ride along too: move them from the home draft into the
        // landing session's draft so the restore below shows them (upload
        // completions target sid and flip them ready there). pendingRefs are
        // the source of truth — the home-creating send (ChatStream) drains
        // them itself, so merging by those ids can't resurrect sent chips.
        const pendingIds = new Set([
          ...docs.map((d) => d.tmpId),
          ...natives.map((n) => n.tmpId),
        ]);
        const home = draftCacheRef.current[prevSlot];
        if (home?.files?.length && pendingIds.size) {
          const moving = home.files.filter((f) => pendingIds.has(f.id));
          const d = draftCacheRef.current[sid] ?? (draftCacheRef.current[sid] = {
            input: "", attachments: [],
          });
          d.files = [...(d.files ?? []), ...moving];
          home.files = home.files.filter((f) => !pendingIds.has(f.id));
        }
        for (const d of docs) void uploadOneDoc(sid, d.file, d.tmpId);
        for (const n of natives) void attachOne(sid, n.path, n.tmpId);
      }
    }
    if (prevSlot && prevSlot !== nextSlot && !isDraftSlot(prevSlot)) confirmBackgroundRows(prevSlot);
    prevSlotRef.current = nextSlot;
    display.cancel();

    if (!session || !sid) {
      curSessionIdRef.current = null;
      resources.setActive(null);
      // Home is its own display slot: the last displayed session's liveness
      // state must NOT leak into it. ChatStream derives running/parked from
      // these mirrored states, and with curSessionIdRef null every background
      // syncDisplay() is a no-op — leaving them stale would keep the home
      // send button disabled long after the user left that session (and no
      // event ever heals it while home is shown). Per-session refs
      // (storeRef/liveBySessionRef/permsRef/…) stay untouched; re-entering a
      // session re-syncs everything via syncDisplay(sid).
      setTranscript(null, EMPTY_MESSAGES, HISTORY_LOADING);
      displayedRunsRef.current = { source: EMPTY_RUNS, snapshot: EMPTY_RUNS };
      setRuns(EMPTY_RUNS);
      setLiveId(null);
      liveIdRef.current = null;
      setPermission(null);
      setPropose(null);
      setStreamAgent(null);
      setServerRunning(false);
      setCompaction(null);
      if (draftSlot !== HOME_SLOT) {
        // 按人隔离的草稿槽：没有草稿就是干净的新草稿（不带入别人的文本、
        // 附件或目录——P03-05「原会话、草稿、附件、目录不随之带入」）。
        const own = draftCacheRef.current[draftSlot];
        setInput(own?.input ?? "");
        setAttachments(own?.attachments ?? []);
        setFileAttachments(own?.files ?? []);
        setTarget(own?.target ?? null);
        pendingDocsRef.current = own?.pendingDocs ?? [];
        pendingPathsRef.current = own?.pendingPaths ?? [];
        return;
      }
      const draft = draftCacheRef.current[HOME_SLOT];
      if (draft) {
        setInput(draft.input);
        setAttachments(draft.attachments);
        setFileAttachments(draft.files ?? []);
        pendingDocsRef.current = draft.pendingDocs ?? [];
        pendingPathsRef.current = draft.pendingPaths ?? [];
      }
      // 手选身份随草稿恢复；已发送的草稿由 createAndSend 清掉 target → 回到默认目标。
      if (draft) setTarget(draft.target ?? null);
      return;
    }

    curSessionIdRef.current = sid;
    resources.setActive(sid);
    connectRef.current = () => connectSession(sid);

    connectSession(sid);

    const history = historyRef.current.get(sid);
    if (!history?.page && !history?.initial) loadInitialHistory(sid);
    appendDevSwapResult();

    // Load the session's goal snapshot for the TopBar chip (goal-design.md).
    // Live updates then arrive via goal.updated / goal.cleared WS events.
    g.loadGoal(sid);
    // 任务清单（plan-orchestration §2/P3）：同款——打开时 REST 拉取，之后
    // plan.updated WS 事件实时刷。
    g.loadPlans(sid);
    // AgentTeam：@ 投递菜单可见范围需要 teams（team.changed 事件持续回流）。
    void g.reloadTeams();

    // Restore draft if any (mentions re-pruned against the restored text so a
    // token the user deleted before switching stays deleted)
    const draft = draftCacheRef.current[sid];
    if (!draft && tabDraftId) setInput(readTabText(tabDraftId));
    if (draft) {
      setInput(draft.input);
      setAttachments(draft.attachments);
      // File chips come back with the draft too — a recalled steer parked in
      // this session's draft must reappear, not vanish.
      setFileAttachments(draft.files ?? []);
      mentionsRef.current[sid] = pruneMentions(draft.mentions ?? [], draft.input);
    }

    syncDisplay(sid);
  // draftSlot 进依赖：首页内切换草稿人（侧栏组名 / 首页「问 X」chip）也走同一份
  // 「存回旧槽、从新槽恢复」。此前只盯 session.id，dev → research 两段首页草稿
  // 之间不触发，原附件 / 文本被带进另一人的新草稿（P03-05 独立另开，qa-shell 复核）。
  // 会话内 draftSlot 恒等于 session.id，不会多跑。
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.id, draftSlot]);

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
  function answerQuestion(id: string, answer: string, optionIndex: number | null, skip: boolean) {
    answerQuestionImpl(ctx, id, answer, optionIndex, skip);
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
    loadHistory, retryInitialHistory, hasOlderHistory, historyRevision,
  };
}
