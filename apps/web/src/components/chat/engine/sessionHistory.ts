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
  resources: SessionResourceManager;
  appendDevSwapResult: () => void;
  dropAbsorbedSteers: (sid: string, mapped: ChatMsg[]) => void;
  getCurrentCtx: () => EngineCtx;
}) {
  const {
    historyRef, storeRef, syncDisplay, liveBySessionRef, busyBySessionRef, serverRunningRef,
    resourceEpochRef, curSessionIdRef,
  } = ctx;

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
    void readHistory(getCurrentCtx(), sid, "latest", (mapped, live) => {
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

  return { loadInitialHistory, confirmBackgroundRows, refreshSessionHistory, warmSessionHistory, retryInitialHistory };
}
