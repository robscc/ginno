"use client";

// sessionHistory — 会话历史的初始加载、后台补拉与终态刷新（自
// useChatStreamEngine.ts 机械拆出，行为逐字一致）：loadInitialHistory /
// confirmBackgroundRows / refreshSessionHistory / warmSessionHistory /
// retryInitialHistory。依赖经参数注入，闭包语义与拆分前一致。

import type { Block } from "@/components/chat/blocks";
import type { SessionResourceManager } from "@/lib/sessionResources";
import {
  adoptLiveDelivery, mergeLiveTurn, mergeSettledHistory, historyFailure, HISTORY_LOADING, readHistory,
} from "./history";
import type { ChatMsg } from "../streamCore";
import type { EngineCtx } from "./ctx";

export function createSessionHistoryOps({
  ctx,
  missingSessionsRef,
  resourcesRef,
  resources,
  appendDevSwapResult,
  dropAbsorbedSteers,
  getCurrentCtx,
}: {
  ctx: EngineCtx;
  missingSessionsRef: { current: Set<string> };
  resourcesRef: { current: SessionResourceManager | null };
  resources: Pick<SessionResourceManager, "isPurged">;
  appendDevSwapResult: () => void;
  dropAbsorbedSteers: (sid: string, mapped: ChatMsg[]) => void;
  getCurrentCtx: () => EngineCtx;
}) {
  const {
    historyRef, storeRef, syncDisplay, liveBySessionRef, busyBySessionRef, serverRunningRef,
    resourceEpochRef, curSessionIdRef,
  } = ctx;

  // Both the initial read and a reconnect can race live events. In particular,
  // the handshake replays parked questions without a turn ID. Match the tool
  // call before adopting the checkpoint ID so there is only one answerable card.
  function commitHistory(sid: string, mapped: ChatMsg[], ephemeral: ChatMsg[], liveAtStart?: string | null) {
    const lid = liveBySessionRef.current[sid];
    const active = lid && storeRef.current[sid]?.find(row => row.id === lid);
    if (active) {
      const qId = (b: Block) => b.kind === "question" ? b.id : undefined;
      const questionIds = new Set(active.blocks.map(qId).filter((id): id is string => !!id));
      const saved = mapped.find(row => row.role === "assistant" && !row.error && !row.teamReply && (
        row.id === active.id || (active.turnId && row.turnId === active.turnId) ||
        row.blocks.some(b => b.kind === "question" && !!b.id && questionIds.has(b.id))
      ));
      if (saved) {
        // A passive read may have begun before a new local send. Its checkpoint
        // can lag that stream, so keep the current blocks unless joining mid-turn.
        const joined = ctx.orphanStreamRef.current[sid] || questionIds.size > 0
          ? mergeLiveTurn(saved, active)
          : adoptLiveDelivery(saved, active);
        liveBySessionRef.current[sid] = saved.id;
        mapped = mapped.map(row => row === saved ? joined : row);
        ephemeral = ephemeral.filter(row => row.id !== lid);
      } else if (!ephemeral.some(row => row.id === lid)) {
        // A live row may already be marked as history after a prior adoption.
        ephemeral = [...ephemeral, { ...active, history: false }];
      }
    }
    // An adopted live bubble already carries history=true. Its terminal
    // event can clear the live ID while a stale checkpoint is in flight.
    const local = ephemeral.slice();
    for (const row of storeRef.current[sid] ?? []) {
      if (!row.history || row.role !== "assistant" || !row.turnId || row.teamReply ||
          row.id === lid || (active && row.turnId === active.turnId)) continue;
      if (row.id === liveAtStart) local.push({ ...row, history: false });
      else if (row.ts !== undefined || row.failed || row.stopped ||
          row.blocks.some(b => b.kind === "file" || b.kind === "image")) local.push(row);
    }
    storeRef.current[sid] = mergeSettledHistory(mapped, local, liveBySessionRef.current[sid]);
  }

  function loadInitialHistory(sid: string) {
    const state = historyRef.current.get(sid) ?? {};
    if (state.page || state.initial?.kind === "loading") return;
    state.initial = HISTORY_LOADING;
    historyRef.current.set(sid, state);
    // Cleanup on session deletion also needs an entry before history arrives.
    storeRef.current[sid] ??= [];
    syncDisplay(sid);
    void readHistory(getCurrentCtx(), sid, "latest", (mapped, ephemeral) => {
      // A reloaded session rebuilds from the checkpoint: entries whose
      // steer_id is already in history were absorbed (their acks died with
      // the old page), so drop them rather than re-sending (design §3.3).
      dropAbsorbedSteers(sid, mapped);
      commitHistory(sid, mapped, ephemeral);
      syncDisplay(sid);
      // store 就绪后补读总线：终态若在切走/重载期间到达，此处补落块。
      appendDevSwapResult();
      if (state.refreshAfterInitial) {
        delete state.refreshAfterInitial;
        refreshSessionHistory(sid);
      }
    }).catch((error: unknown) => {
      if (historyRef.current.get(sid) !== state || state.page) return;
      const reason = historyFailure(error);
      state.initial = { kind: "failed", error: reason };
      const hinted = state.refreshAfterInitial;
      delete state.refreshAfterInitial;
      if (hinted && retryable(reason) && curSessionIdRef.current === sid) {
        loadInitialHistory(sid);
        return;
      }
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

  function idle(sid: string) {
    return !liveBySessionRef.current[sid] && !busyBySessionRef.current[sid] &&
      !serverRunningRef.current[sid] && !ctx.compactionRef.current[sid];
  }

  /** A cached tab may be stale even if the session list timestamp is unchanged.
   * Leave failed cold loads and streaming turns to their own recovery paths. */
  function revalidateVisibleHistory(sid: string) {
    const state = historyRef.current.get(sid);
    if (curSessionIdRef.current !== sid || !state?.page || state.refresh || !idle(sid)) return;
    refreshSessionHistory(sid, 0, false);
  }

  function retryable(reason: ReturnType<typeof historyFailure>) {
    return reason.kind === "connection" || (reason.kind === "http" && (reason.status === 429 || reason.status >= 500));
  }

  /** Refresh the cached tail after missed activity without replaying sends. */
  function refreshSessionHistory(sid: string, attempt = 0, expectChange = true) {
    if (missingSessionsRef.current.has(sid) || resources.isPurged(sid)) return;
    const state = historyRef.current.get(sid);
    if (!state?.page) {
      loadInitialHistory(sid);
      const loading = historyRef.current.get(sid);
      if (loading) loading.refreshAfterInitial = true;
      return;
    }
    if (state.refresh) {
      state.refresh.again = true;
      return;
    }
    const liveAtStart = liveBySessionRef.current[sid];
    const revision = state.page.revision;
    const sent = ctx.sendSeqRef.current[sid];
    const refresh = { again: false, ended: state.tailStatus?.tail === "reading" };
    state.refresh = refresh;
    const epoch = resourceEpochRef.current[sid];
    const current = () => historyRef.current.get(sid) === state && epoch === resourceEpochRef.current[sid];
    const wasIdle = idle(sid);
    const startRows = storeRef.current[sid];
    const visible = () => current() && curSessionIdRef.current === sid && idle(sid);
    const checking = () => {
      if (visible() && state.refresh === refresh) {
        state.tailStatus = { kind: "ready", tail: refresh.ended ? "reading" : "checking" };
        syncDisplay(sid);
      }
    };
    const recovering = !!state.tailStatus && state.tailStatus.tail !== "recovered";
    if (recovering) checking();
    const progress = setTimeout(checking, 1000);
    let committed = false;
    const work = readHistory(getCurrentCtx(), sid, "latest", (mapped, live) => {
      commitHistory(sid, mapped, live, liveAtStart);
      committed = true;
      delete state.tailStatus;
      syncDisplay(sid);
    }, undefined, {
      // An idle response must not rewind either a new stream or a completed
      // turn. A stale snapshot also cannot acknowledge a newer heartbeat.
      accept: page => {
        if (state.observedCheckpoint && page.checkpoint !== state.observedCheckpoint) return false;
        if (!wasIdle) return true;
        if (!idle(sid) || ctx.sendSeqRef.current[sid] !== sent) return false;
        const rows = storeRef.current[sid];
        if (rows === startRows) return true;
        // A new persisted row supersedes this read. Local-only deliveries and
        // unsent drafts must still be merged with the saved user message.
        const before = startRows?.filter(row => row.history) ?? [];
        const now = rows?.filter(row => row.history) ?? [];
        return now.length === before.length && now.every((row, i) => row === before[i]);
      },
    });
    const pending = state.pending;
    const finish = (failed: boolean, retry = false) => {
      clearTimeout(progress);
      if (state.refresh !== refresh) return;
      delete state.refresh;
      if (!current()) return;
      if (refresh.again) {
        refreshSessionHistory(sid);
      } else if (retry && attempt < 2 && visible()) {
        // Retry only this read, yielding to a newer read or turn.
        setTimeout(() => {
          if (visible() && ctx.sendSeqRef.current[sid] === sent && state.pending === pending) {
            refreshSessionHistory(sid, attempt + 1, expectChange);
          } else if (current() && !state.refresh && state.tailStatus?.tail !== "failed") {
            delete state.tailStatus;
            syncDisplay(sid);
          }
        }, attempt ? 1800 : 450);
      } else if (failed && visible()) {
        state.tailStatus = { kind: "ready", tail: "failed" };
        syncDisplay(sid);
      } else if (committed && recovering && visible()) {
        const restored = { kind: "ready", tail: "recovered" } as const;
        state.tailStatus = restored;
        syncDisplay(sid);
        setTimeout(() => {
          if (current() && state.tailStatus === restored) {
            delete state.tailStatus;
            syncDisplay(sid);
          }
        }, 2000);
      } else if (state.tailStatus?.tail === "checking" || state.tailStatus?.tail === "reading") {
        delete state.tailStatus;
        syncDisplay(sid);
      }
    };
    // A terminal notification can precede checkpoint publication. Ordinary
    // cached-tab reads have no reason to expect a different revision.
    void work.then(
      () => finish(false, committed && expectChange && state.page?.revision === revision),
      (error: unknown) => finish(true, retryable(historyFailure(error))),
    );
  }

  function retryTailHistory(sid: string) {
    if (historyRef.current.get(sid)?.tailStatus?.tail === "failed") revalidateVisibleHistory(sid);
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

  return { loadInitialHistory, confirmBackgroundRows, refreshSessionHistory, revalidateVisibleHistory, warmSessionHistory, retryInitialHistory, retryTailHistory };
}
