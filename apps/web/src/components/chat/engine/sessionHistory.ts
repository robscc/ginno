"use client";

// sessionHistory — 会话历史的初始加载、后台补拉与终态刷新（自
// useChatStreamEngine.ts 机械拆出，行为逐字一致）：loadInitialHistory /
// confirmBackgroundRows / refreshSessionHistory / warmSessionHistory /
// retryInitialHistory。依赖经参数注入，闭包语义与拆分前一致。

import type { Block } from "@/components/chat/blocks";
import type { SessionResourceManager } from "@/lib/sessionResources";
import {
  appendLiveHistory, mergeLiveTurn, mergeSettledHistory, historyFailure, HISTORY_LOADING, readHistory,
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
  function commitHistory(sid: string, mapped: ChatMsg[], ephemeral: ChatMsg[], initial: boolean) {
    const lid = liveBySessionRef.current[sid];
    const active = lid && storeRef.current[sid]?.find(row => row.id === lid);
    if (active) {
      const qId = (b: Block) => b.kind === "question" ? b.id : undefined;
      const questionIds = new Set(active.blocks.map(qId).filter((id): id is string => !!id));
      const saved = mapped.find(row => row.role === "assistant" && (
        row.id === active.id || (active.turnId && row.turnId === active.turnId) ||
        row.blocks.some(b => b.kind === "question" && !!b.id && questionIds.has(b.id))
      ));
      if (saved) {
        // A passive read may have begun before a new local send. Its checkpoint
        // can lag that stream, so keep the current blocks unless joining mid-turn.
        const joined = initial || ctx.orphanStreamRef.current[sid] || questionIds.size > 0
          ? mergeLiveTurn(saved, active)
          : { ...saved, ...active, id: saved.id, history: true };
        liveBySessionRef.current[sid] = saved.id;
        mapped = mapped.map(row => row === saved ? joined : row);
        ephemeral = ephemeral.filter(row => row.id !== lid);
      } else if (!ephemeral.some(row => row.id === lid)) {
        // A live row may already be marked as history after a prior adoption.
        ephemeral = [...ephemeral, { ...active, history: false }];
      }
    }
    storeRef.current[sid] = initial
      ? appendLiveHistory(mapped, ephemeral)
      : mergeSettledHistory(mapped, ephemeral, liveBySessionRef.current[sid]);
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
      commitHistory(sid, mapped, ephemeral, true);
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

  function idle(sid: string) {
    return !liveBySessionRef.current[sid] && !busyBySessionRef.current[sid] &&
      !serverRunningRef.current[sid] && !ctx.compactionRef.current[sid];
  }

  /** A cached tab may be stale even if the session list timestamp is unchanged.
   * Leave failed cold loads and streaming turns to their own recovery paths. */
  function revalidateVisibleHistory(sid: string) {
    const state = historyRef.current.get(sid);
    if (curSessionIdRef.current !== sid || !state?.page || !idle(sid)) return;
    refreshSessionHistory(sid);
  }

  /** Refresh the cached tail after missed activity without replaying sends. */
  function refreshSessionHistory(sid: string, attempt = 0) {
    if (missingSessionsRef.current.has(sid) || resources.isPurged(sid)) return;
    const state = historyRef.current.get(sid);
    if (!state?.page) {
      if (state?.initial?.kind !== "loading") loadInitialHistory(sid);
      else {
        const epoch = resourceEpochRef.current[sid];
        void state.pending?.then(() => {
          if (epoch === resourceEpochRef.current[sid] && historyRef.current.get(sid) === state && state.page) {
            refreshSessionHistory(sid);
          }
        });
      }
      return;
    }
    if (state.refresh) {
      state.refresh.again = true;
      return;
    }
    const refresh = { again: false };
    state.refresh = refresh;
    const epoch = resourceEpochRef.current[sid];
    const current = () => historyRef.current.get(sid) === state && epoch === resourceEpochRef.current[sid];
    const work = readHistory(getCurrentCtx(), sid, "latest", (mapped, live) => {
      commitHistory(sid, mapped, live, false);
      syncDisplay(sid);
    });
    const pending = state.pending;
    const finish = (retryable: boolean) => {
      if (state.refresh !== refresh) return;
      delete state.refresh;
      if (!current()) return;
      if (refresh.again) {
        refreshSessionHistory(sid);
      } else if (retryable && attempt < 2 && curSessionIdRef.current === sid) {
        // A settled, fully connected tab may never get another event. Retry
        // only this read, never an invoke, and yield to a newer read or turn.
        setTimeout(() => {
          if (current() && state.pending === pending && curSessionIdRef.current === sid && idle(sid)) {
            refreshSessionHistory(sid, attempt + 1);
          }
        }, attempt ? 1800 : 450);
      }
    };
    void work.then(() => finish(false), (error: unknown) => {
      const reason = historyFailure(error);
      finish(reason.kind === "connection" || (reason.kind === "http" && reason.status >= 500));
    });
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

  return { loadInitialHistory, confirmBackgroundRows, refreshSessionHistory, revalidateVisibleHistory, warmSessionHistory, retryInitialHistory };
}
