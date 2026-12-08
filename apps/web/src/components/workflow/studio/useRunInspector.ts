"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "@/lib/runtime";
import type { WorkflowRun, WorkflowRunEvent } from "@/lib/types";

export interface NodeStat {
  latencyMs?: number;
  tokens?: number;
  /** node_exit.cached — step replayed from the cross-run result cache. */
  cached?: boolean;
}

type WsFrame = {
  event?: string;
  [k: string]: unknown;
};

/**
 * Live view of one run (design B P2): the run-scoped WebSocket is the primary
 * transport — connect yields a full `run.snapshot` (run JSON + events.jsonl
 * replay), then `run.event` frames append by `seq` (dedup makes a reconnect's
 * fresh snapshot harmless). Falls back to 1.5s REST polling after two failed
 * connects, so the observer survives an old sidecar or a blocked WS.
 *
 * Returns the same shape the polling version did — RunObserver doesn't care
 * which transport is live.
 */
const EMPTY_EVENTS: WorkflowRunEvent[] = [];

export function useRunInspector(runId: string | null, workflowId?: string) {
  const selection = useMemo(() => ({ runId, workflowId }), [runId, workflowId]);
  const [snapshot, setSnapshot] = useState<{
    selection: typeof selection;
    run: WorkflowRun | null;
    events: WorkflowRunEvent[];
    status: "loading" | "ready" | "missing" | "error";
    live: boolean;
  } | null>(null);
  const refreshRef = useRef<{ selection: typeof selection; read: () => Promise<void> } | null>(null);

  useEffect(() => {
    if (!runId) return;
    let alive = true;
    let ws: WebSocket | null = null;
    let reconnect: ReturnType<typeof setTimeout> | null = null;
    let poll: ReturnType<typeof setInterval> | null = null;
    let fails = 0;
    let socketRevision = 0;
    let pendingRead: Promise<void> | null = null;
    let lastSeq = 0;
    let current: NonNullable<typeof snapshot> = {
      selection, run: null, events: EMPTY_EVENTS, status: "loading", live: false,
    };

    const update = (patch: Partial<typeof current>) => {
      current = { ...current, ...patch };
      setSnapshot(current);
    };
    const appendEvents = (incoming: WorkflowRunEvent[]) => {
      if (!current.run) return;
      const fresh = incoming.filter((e) => (e.seq ?? 0) > lastSeq);
      if (!fresh.length) return;
      for (const e of fresh) lastSeq = Math.max(lastSeq, e.seq ?? 0);
      const bySeq = new Map([...current.events, ...fresh].map((e) => [e.seq, e]));
      update({ events: [...bySeq.values()].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0)) });
    };
    const applySnapshot = (run: WorkflowRun | null, events: WorkflowRunEvent[], replace = false) => {
      if (!run || run.id !== runId || (workflowId !== undefined && run.workflow_id !== workflowId)) {
        lastSeq = 0;
        update({ run: null, events: EMPTY_EVENTS, status: "missing" });
        return;
      }
      if (replace) lastSeq = 0;
      update({ run, events: replace ? EMPTY_EVENTS : current.events, status: "ready" });
      appendEvents(events);
    };
    const stopPolling = () => {
      if (poll) clearInterval(poll);
      poll = null;
    };
    const read = () => {
      if (pendingRead) return pendingRead;
      const revision = socketRevision;
      pendingRead = Promise.all([api.getWorkflowRunEvents(runId), api.getWorkflowRun(runId)])
        .then(([ev, one]) => {
          if (!alive || revision !== socketRevision) return;
          if (!one.ok) throw new Error("Unable to read run");
          applySnapshot(one.run, ev.events || []);
          if (current.status === "missing" || (current.run && !["running", "paused"].includes(current.run.status))) {
            stopPolling();
          }
        })
        .catch(() => {
          if (alive && revision === socketRevision && !current.run) update({ status: "error" });
        })
        .finally(() => { pendingRead = null; });
      return pendingRead;
    };
    refreshRef.current = { selection, read };

    const startPolling = () => {
      if (poll) return;
      void read();
      poll = setInterval(read, 1500);
    };
    const handle = (f: WsFrame) => {
      switch (f.event) {
        case "run.snapshot":
          socketRevision += 1;
          applySnapshot((f.run as WorkflowRun | undefined) ?? null, (f.events as WorkflowRunEvent[]) || [], true);
          break;
        case "run.missing":
          socketRevision += 1;
          applySnapshot(null, []);
          break;
        case "run.event":
          if (!current.run) break;
          socketRevision += 1;
          appendEvents([f.payload as WorkflowRunEvent]);
          break;
        case "run.steps":
          if (!current.run) break;
          socketRevision += 1;
          update({ run: { ...current.run, steps: f.steps as WorkflowRun["steps"] } });
          break;
        case "run.status":
          if (!current.run) break;
          socketRevision += 1;
          update({
            run: {
              ...current.run,
              status: (f.status as string) ?? current.run.status,
              error: (f.error as string | undefined) ?? current.run.error,
              pending_interrupt: (f.pending_interrupt as WorkflowRun["pending_interrupt"]) ?? null,
            },
          });
          break;
        default:
          break;
      }
    };

    const retryConnect = () => {
      fails += 1;
      if (fails >= 2) startPolling();
      else reconnect = setTimeout(connect, 3000);
    };
    const connect = () => {
      try {
        ws = api.openRunSocket(runId);
      } catch {
        retryConnect();
        return;
      }
      ws.onopen = () => {
        if (!alive) return;
        update({ live: true });
        stopPolling();
      };
      ws.onmessage = (m) => {
        if (!alive) return;
        try {
          const frame = JSON.parse(m.data as string) as WsFrame;
          if (frame.event === "run.snapshot") fails = 0;
          handle(frame);
        } catch {
          /* malformed frame — ignore */
        }
      };
      ws.onclose = () => {
        if (!alive) return;
        update({ live: false });
        if (current.status !== "missing") retryConnect();
      };
    };
    connect();

    return () => {
      alive = false;
      refreshRef.current = null;
      stopPolling();
      if (reconnect) clearTimeout(reconnect);
      if (ws) {
        ws.onclose = null;
        ws.close();
      }
    };
  }, [selection, runId, workflowId]);

  const refresh = useCallback(async () => {
    const active = refreshRef.current;
    if (active?.selection === selection) await active.read();
  }, [selection]);
  const selected = snapshot?.selection === selection ? snapshot : null;
  const run = selected?.run ?? null;
  const events = selected?.events ?? EMPTY_EVENTS;
  const loading = !!runId && (!selected || selected.status === "loading");
  const unavailable = selected?.status === "missing" || selected?.status === "error";
  const live = !!run && !!selected?.live;

  /** Status per node id, for colouring the canvas. */
  const nodeStatus = useMemo(() => {
    const out: Record<string, string> = {};
    for (const s of run?.steps || []) out[s.id] = s.status;
    return out;
  }, [run]);

  /** Per-node latency (node_enter→node_exit) and tokens (node_exit.usage). */
  const nodeStats = useMemo(() => {
    const enter: Record<string, number> = {};
    const stats: Record<string, NodeStat> = {};
    for (const e of events) {
      const nid = e.node_id;
      if (!nid) continue;
      if (e.kind === "node_enter" && typeof e.ts === "number") enter[nid] = e.ts;
      if (e.kind === "node_exit" && typeof e.ts === "number") {
        const s = (stats[nid] ??= {});
        if (enter[nid] !== undefined) s.latencyMs = Math.max(0, (e.ts - enter[nid]) * 1000);
        if (e.cached) s.cached = true;
        const u = e.usage;
        if (u) s.tokens = (s.tokens || 0) + (u.input_tokens || 0) + (u.output_tokens || 0);
      }
    }
    return stats;
  }, [events]);

  return { run, events, loading, unavailable, live, nodeStatus, nodeStats, refresh };
}