"use client";

// useSessionRecap — owns the session recap card state, cached fetch on session
// switch, manual /recap generation, and the two automatic triggers (long turn
// end / reopening on a later day). The runtime dedupes & caches automatic
// recaps, so these triggers cannot bill the same recap twice.

import { useCallback, useEffect, useRef, useState } from "react";
import { generateSessionRecap, getSessionRecap, type SessionRecap } from "@/lib/api/sessions";
import type { SessionMeta } from "@/lib/types";
import type { ChatMsg } from "./streamCore";
import { isLongAssistantTurn, shouldAutoRecapOnOpen } from "./recapTrigger";

export interface SessionRecapState {
  /** Session this state belongs to; guards the one-frame flash on switch. */
  forSid?: string | null;
  recap: SessionRecap | null;
  loaded: boolean;
  loading: boolean;
  error: string | null;
  expanded: boolean;
  dismissedAt: number | null;
}

const EMPTY: SessionRecapState = {
  forSid: null,
  recap: null,
  loaded: false,
  loading: false,
  error: null,
  expanded: false,
  dismissedAt: null,
};

export function useSessionRecap(
  session: SessionMeta | null | undefined,
  messages: readonly ChatMsg[],
  running: boolean,
) {
  const sid = session?.id ?? null;
  const [state, setState] = useState<SessionRecapState>(EMPTY);
  const sidRef = useRef<string | null>(sid);
  sidRef.current = sid;
  const seqRef = useRef(0);
  const autoOpenRef = useRef<string | null>(null);
  const autoTurnRef = useRef<string>("");
  const prevRunningRef = useRef(false);
  const stateRef = useRef(state);
  stateRef.current = state;

  const generate = useCallback(async (trigger: "manual" | "auto") => {
    const id = sidRef.current;
    if (!id) return;
    const manual = trigger === "manual";
    if (manual) {
      setState((prev) => ({ ...prev, loading: true, error: null, expanded: true, dismissedAt: null }));
    }
    try {
      const res = await generateSessionRecap(id, trigger);
      if (sidRef.current !== id) return;
      if (res.recap) {
        setState((prev) => {
          const same = prev.recap?.generated_at === res.recap!.generated_at;
          return {
            ...prev,
            recap: res.recap,
            loaded: true,
            loading: false,
            error: manual && !res.ok ? res.outcome : null,
            expanded: manual ? true : prev.expanded,
            dismissedAt: same ? prev.dismissedAt : null,
          };
        });
      } else {
        setState((prev) => ({
          ...prev,
          loaded: true,
          loading: false,
          error: manual ? (res.outcome || "generation_failed") : prev.error,
        }));
      }
    } catch {
      if (sidRef.current !== id) return;
      setState((prev) => ({
        ...prev,
        loading: false,
        error: manual ? "network" : prev.error,
      }));
    }
  }, []);

  // Session switch: reset, clear in-flight guards, read the cached recap.
  useEffect(() => {
    const seq = ++seqRef.current;
    autoOpenRef.current = null;
    autoTurnRef.current = "";
    prevRunningRef.current = false;
    if (!sid) {
      setState(EMPTY);
      return;
    }
    setState({ ...EMPTY, forSid: sid, loaded: false });
    let alive = true;
    getSessionRecap(sid)
      .then((res) => {
        if (!alive || seq !== seqRef.current) return;
        setState((prev) => ({ ...prev, recap: res.recap ?? null, loaded: true }));
      })
      .catch(() => {
        if (alive && seq === seqRef.current) setState((prev) => ({ ...prev, loaded: true }));
      });
    return () => {
      alive = false;
    };
  }, [sid]);

  // Auto trigger 1: reopening on a later day than the last recap / activity.
  useEffect(() => {
    if (!sid || state.forSid !== sid || !state.loaded || autoOpenRef.current === sid) return;
    if (!shouldAutoRecapOnOpen(state.recap, session, messages)) return;
    autoOpenRef.current = sid;
    void generate("auto");
  }, [sid, state.forSid, state.loaded, state.recap, session, messages, generate]);

  // Auto trigger 2: a long turn just finished.
  useEffect(() => {
    if (!sid) return;
    const wasRunning = prevRunningRef.current;
    prevRunningRef.current = running;
    if (!wasRunning || running) return;
    for (let i = messages.length - 1; i >= 0; i--) {
      const message = messages[i];
      if (message.role !== "assistant") continue;
      const key = `${sid}:${message.turnId || message.id}`;
      if (isLongAssistantTurn(message) && autoTurnRef.current !== key) {
        autoTurnRef.current = key;
        void generate("auto");
      }
      break;
    }
  }, [sid, running, messages, generate]);

  const generateManual = useCallback(() => {
    void generate("manual");
  }, [generate]);

  const toggle = useCallback(() => {
    setState((prev) => ({ ...prev, expanded: !prev.expanded }));
  }, []);

  const collapse = useCallback(() => {
    setState(prev => prev.expanded ? { ...prev, expanded: false } : prev);
  }, []);

  const dismiss = useCallback(() => {
    setState((prev) => ({ ...prev, dismissedAt: prev.recap?.generated_at ?? Date.now() }));
  }, []);

  // Never expose the previous session's recap during the switch frame.
  const visibleState = state.forSid === sid ? state : EMPTY;
  return { state: visibleState, generateManual, toggle, collapse, dismiss };
}
