"use client";

// activityChannel — 全局轻量活动通道（自 useChatStreamEngine.ts 机械拆出，
// 行为逐字一致）：全局 session.activity.hint socket（休眠会话也收得到）+
// /api/running 轮询兜底，负责唤醒、历史补拉与「回复完成」通知。

import { useEffect } from "react";
import { listRunning, openSocket, wsActivityUrl } from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import { SESSION_ACTIVITY_CHANGED } from "@/lib/sessionActivity";
import type { EngineCtx } from "./ctx";
import type { SessionResourceManager } from "@/lib/sessionResources";

export function useActivityChannel({
  ctx,
  resources,
  coldActivity,
  activitySnapshotRef,
  runningTasks,
  refreshSessionHistory,
  getCurrentCtx,
}: {
  ctx: EngineCtx;
  resources: SessionResourceManager;
  coldActivity: { current: Set<string> };
  activitySnapshotRef: { current: { running: Set<string>; waiting: Set<string> } };
  runningTasks: { current: Set<string> | undefined };
  refreshSessionHistory: (sid: string) => void;
  getCurrentCtx: () => EngineCtx;
}) {
  const { socketsRef, activeSidRef, i18nRef } = ctx;

  // Single lightweight global activity channel: reaches dormant sessions even
  // when they have no per-session socket. Durable fallback: /api/running poll.
  useEffect(() => {
    let alive = true;
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;
    let handshake: ReturnType<typeof setTimeout> | undefined;
    let missedActivity = false;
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
      if (kind === "session.resumed") {
        window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
        return;
      }
      if (!resources.hasSession(sid)) {
        // A session created by another client can precede its list entry.
        void getCurrentCtx().g.reloadSessions();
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
        window.dispatchEvent(new Event(SESSION_ACTIVITY_CHANGED));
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

    const scheduleRetry = () => {
      if (!alive || retry !== null) return;
      missedActivity = true;
      retry = setTimeout(() => {
        retry = null;
        open();
      }, 2000);
    };
    const open = () => {
      if (!alive || ws) return;
      let socket: WebSocket;
      try {
        socket = openSocket(wsActivityUrl());
      } catch {
        scheduleRetry();
        return;
      }
      ws = socket;
      const current = () => alive && ws === socket;
      const disconnect = () => {
        if (!current()) return;
        clearTimeout(handshake);
        ws = null;
        scheduleRetry();
      };
      const fail = () => {
        if (!current()) return;
        disconnect();
        try { socket.close(); } catch { /* already closed */ }
      };
      handshake = setTimeout(fail, 8000);
      socket.onopen = () => {
        if (!current()) return;
        clearTimeout(handshake);
        if (missedActivity) {
          missedActivity = false;
          resources.onTransportReset();
          void getCurrentCtx().g.reloadSessions();
        }
        void reconcileRunning();
      };
      socket.onmessage = (e) => {
        if (!current()) return;
        try { handleHint(JSON.parse(e.data)); } catch { /* ignore malformed */ }
      };
      socket.onclose = disconnect;
      socket.onerror = fail;
    };
    const online = () => {
      if (retry === null) return;
      clearTimeout(retry);
      retry = null;
      open();
    };
    window.addEventListener("online", online);
    open();
    const poll = setInterval(() => { resources.checkIdle(); void reconcileRunning(); }, 10000);
    const onActivity = () => { void reconcileRunning(); };
    window.addEventListener(SESSION_ACTIVITY_CHANGED, onActivity);
    return () => {
      alive = false;
      clearInterval(poll);
      clearTimeout(handshake);
      window.removeEventListener("online", online);
      if (retry) clearTimeout(retry);
      window.removeEventListener(SESSION_ACTIVITY_CHANGED, onActivity);
      if (ws) { ws.onclose = null; try { ws.close(); } catch { /* ignore */ } }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resources]);


}
