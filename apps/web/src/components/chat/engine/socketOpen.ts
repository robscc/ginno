"use client";

// socketOpen — 每个会话的 WebSocket 建连与帧处理（自 useChatStreamEngine.ts
// 机械拆出，行为逐字一致）：sock.onopen 的握手/turn_state 探测/遗言拉取/
// ping 与 watch 定时器、onmessage 的事件分发与历史刷新、onerror/onclose 的
// 重连交接。依赖经参数注入，闭包语义与拆分前逐 render 重建一致。

import {
  listLastwordsPending,
  openSessionSocket,
} from "@/lib/runtime";
import { FIND_HISTORY_CHANGED } from "@/lib/sessionFindCache";
import { SESSION_ACTIVITY_CHANGED } from "@/lib/sessionActivity";
import { trackReasoningSummaries } from "@/lib/reasoningSummaryStream";
import { resyncDevSwapRun } from "@/lib/devswap/bus";
import { closePendingBlocks, isReplyPlaceholder } from "../streamCore";
import type { EngineCtx } from "./ctx";
import type { SessionResourceManager } from "@/lib/sessionResources";

const SESSION_ACTIVITY_EVENTS = new Set([
  "turn.state", "turn.start", "turn.stopped", "message.end", "error",
  "worker.question_resolved", "user.question", "permission.request", "version.propose",
  "goal.updated", "goal.cleared", "goal.archived",
]);

export function createOpenSessionSocketNow({
  ctx,
  missingSessionsRef,
  resourcesRef,
  socketGenRef,
  coldActivity,
  handle,
  abandonLiveTurn,
  armSocketReady,
  refreshSessionHistory,
  confirmBackgroundRows,
  showComposerHint,
  clearSessionTimers,
  getCurrentCtx,
}: {
  ctx: EngineCtx;
  missingSessionsRef: { current: Set<string> };
  resourcesRef: { current: SessionResourceManager | null };
  socketGenRef: { current: Record<string, number> };
  coldActivity: { current: Set<string> };
  handle: (sid: string, ev: { event: string; [k: string]: unknown }) => void;
  abandonLiveTurn: (sid: string) => void;
  armSocketReady: (sid: string) => void;
  refreshSessionHistory: (sid: string) => void;
  confirmBackgroundRows: (sid: string) => void;
  showComposerHint: (msg: string) => void;
  clearSessionTimers: (sid: string) => void;
  getCurrentCtx: () => EngineCtx;
}) {
  const {
    g, socketsRef, statusRef, syncDisplay, socketReadyRef, lastSeenRef,
    probeSeqRef, ioSeqRef, liveBySessionRef, busyBySessionRef, reconcileTimerRef,
    pingTimerRef, watchTimerRef, compactionRef, i18nRef, curSessionIdRef, storeRef,
    historyRef, permsRef, proposeRef, serverRunningRef,
  } = ctx;

  // Open (or reuse) a per-session WebSocket. Sockets stay open when the user
  // switches sessions while the session is protected; ordinary idle sessions
  // are actively slept by the resource manager after 60s.
  function openSessionSocketNow(sid: string) {
    if (missingSessionsRef.current.has(sid) || resourcesRef.current?.isPurged(sid)) return;
    const existing = socketsRef.current[sid];
    if (existing && (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING)) return;
    // A CLOSING socket may not deliver close until after its replacement.
    clearSessionTimers(sid);
    delete socketsRef.current[sid];
    const generation = (socketGenRef.current[sid] = (socketGenRef.current[sid] ?? 0) + 1);
    statusRef.current[sid] = "connecting";
    syncDisplay(sid);
    function disconnected() {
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
    }
    let sock: WebSocket;
    try {
      sock = openSessionSocket(sid);
    } catch (error) {
      socketReadyRef.current[sid]?.reject(error);
      disconnected();
      return;
    }
    // The new socket won't replay frames that arrived between subscriptions.
    // Keep this marker local to its generation, including when the gap spans a whole turn.
    let catchUp = false;
    let firstProbe = true;
    let sawTerminal = false;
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
      if (lastSeenRef.current[sid]) {
        void g.reloadProviders();
        catchUp = historyRef.current.has(sid);
      }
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
          const check = curSessionIdRef.current === sid && !document.hidden && historyRef.current.get(sid)?.page;
          try { s.send(JSON.stringify({ type: "ping", ...(check && { check_history: true }) })); }
          catch { /* ignore */ }
        }
      }, 20000);
      watchTimerRef.current[sid] = setInterval(() => {
        if (socketGenRef.current[sid] !== generation) return;
        if (Date.now() - (lastSeenRef.current[sid] ?? Date.now()) > 45000) {
          try { socketsRef.current[sid]?.close(); } catch { /* ignore */ }
        }
        if (liveBySessionRef.current[sid] || busyBySessionRef.current[sid] ||
            serverRunningRef.current[sid] || compactionRef.current[sid]) {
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
          checkpoint?: string; compaction_outcome?: string; running?: boolean; text?: string;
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
          if (!getCurrentCtx().onSessionMissing(sid, sock, ev.turn_id)) {
            const live = liveBySessionRef.current[sid];
            storeRef.current[sid] = (storeRef.current[sid] ?? [])
              .filter((m) => m.id !== live || !isReplyPlaceholder(m.blocks))
              .map((m) => m.id === live ? { ...m, blocks: closePendingBlocks(m.blocks) } : m);
            abandonLiveTurn(sid);
            if (curSessionIdRef.current === sid) showComposerHint(i18nRef.current.tr("sendFailed.sessionMissing"));
          }
          sock.close();
          syncDisplay(sid);
          return;
        }
        if (ev.event === "pong" && typeof ev.checkpoint === "string") {
          const state = historyRef.current.get(sid);
          if (curSessionIdRef.current === sid && !document.hidden && state?.page && state.checkpoint !== ev.checkpoint &&
              !liveBySessionRef.current[sid] && !busyBySessionRef.current[sid] &&
              !serverRunningRef.current[sid] && !compactionRef.current[sid]) {
            const changed = state.observedCheckpoint !== ev.checkpoint;
            state.observedCheckpoint = ev.checkpoint;
            if (!state.refresh && (changed || state.tailStatus?.tail !== "failed")) refreshSessionHistory(sid);
          }
          return;
        }
        if (ev.event === "session.activity.changed") {
          // This arrives after the server releases the turn lock. If the socket
          // missed the whole turn, the running poll sees idle both before and after.
          if (!sawTerminal && historyRef.current.has(sid) && !liveBySessionRef.current[sid] &&
              !busyBySessionRef.current[sid] && !serverRunningRef.current[sid]) {
            refreshSessionHistory(sid);
          }
          sawTerminal = false;
          window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
          return;
        }
        if (!acceptSummaryFrame(ev)) return;
        const terminal = ev.event === "message.end" || ev.event === "turn.stopped" || ev.event === "error";
        const changesHistory = terminal || ["history.cleared", "context.microcompacted", "context.compacted"].includes(ev.event) ||
          (ev.event === "notice" && ev.compaction_outcome === "saved");
        const revision = changesHistory ? historyRef.current.get(sid)?.page?.revision : undefined;
        const idleProbe = ev.event === "turn.state" && ev.running === false;
        // A probe can be the only evidence of an external turn. Its terminal
        // frame may arrive before any delta, with no local bubble to reconcile.
        if (ev.event === "turn.state") {
          // A parked question can stay open indefinitely. Restore its context
          // now, then verify the final reply when the resumed turn settles.
          if (firstProbe && catchUp && ev.running) refreshSessionHistory(sid);
          firstProbe = false;
          if (ev.running && !liveBySessionRef.current[sid]) catchUp = true;
        }
        if (ev.event === "turn.start") sawTerminal = false;
        if (terminal) {
          sawTerminal = true;
          coldActivity.current.delete(sid);
          // message.end carries a short notification preview, never the full answer.
          if (ev.event === "message.end" && ev.turn_id && ev.text) {
            const live = liveBySessionRef.current[sid];
            const row = live && storeRef.current[sid]?.find(m => m.id === live);
            // A tool, reasoning block or a few deltas are not a complete reply.
            // The preview is only evidence of a gap, never text to append.
            if (!row) catchUp = true;
            else if (row.turnId === ev.turn_id) {
              let prefix = "";
              for (const block of row.blocks) {
                if (block.kind !== "text") continue;
                prefix = (prefix + block.text).trimStart();
                if (prefix.length >= ev.text.length) break;
              }
              if (!prefix.startsWith(ev.text)) catchUp = true;
            }
          }
        }
        // The turn handlers already reconcile interrupted live sends and orphan
        // streams. Don't race their history read or judge a send newer than the probe.
        let refresh = false;
        if (catchUp && (terminal || idleProbe)) {
          const staleProbe = idleProbe && (ctx.sendSeqRef.current[sid] ?? 0) > (probeSeqRef.current[sid] ?? 0);
          if (!staleProbe) {
            catchUp = false;
            refresh = !ctx.orphanStreamRef.current[sid] &&
              !(idleProbe && (liveBySessionRef.current[sid] || busyBySessionRef.current[sid]));
          }
        }
        handle(sid, ev);
        if (refresh) {
          refreshSessionHistory(sid);
          const read = historyRef.current.get(sid)?.refresh;
          if (terminal && read) read.ended = true;
        } else if (ev.event === "message.end" && curSessionIdRef.current !== sid) confirmBackgroundRows(sid);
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
      if (socketGenRef.current[sid] !== generation || socketsRef.current[sid] !== sock) return;
      clearSessionTimers(sid);
      socketReadyRef.current[sid]?.reject(new Error("socket closed"));
      delete socketsRef.current[sid];
      disconnected();
    };
  }

  return openSessionSocketNow;
}
