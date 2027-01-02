"use client";

// useSessionRecap — owns the session recap card state, cached fetch on session
// switch, manual /recap generation, and the two automatic triggers (long turn
// end / reopening on a later day). The runtime dedupes & caches automatic
// recaps, so these triggers cannot bill the same recap twice.

import { useCallback, useEffect, useRef, useState } from "react";
import { generateSessionRecap, getSessionRecap, type SessionRecap } from "@/lib/api/sessions";
import { dismissalKey, readDismissal, recapVersion, saveDismissal } from "@/lib/recapDismissal";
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
  dismissedVersion: string | null;
}

const EMPTY: SessionRecapState = {
  forSid: null,
  recap: null,
  loaded: false,
  loading: false,
  error: null,
  expanded: false,
  dismissedVersion: null,
};

export function useSessionRecap(
  session: SessionMeta | null | undefined,
  messages: readonly ChatMsg[],
  running: boolean,
  onHiddenResult: (outcome: string) => void,
) {
  const sid = session?.id ?? null;
  const [state, setState] = useState<SessionRecapState>(EMPTY);
  const sidRef = useRef<string | null>(sid);
  sidRef.current = sid;
  const seqRef = useRef<symbol>();
  const autoOpenRef = useRef<string | null>(null);
  const autoTurnRef = useRef<string>("");
  const prevRunningRef = useRef(false);
  const resultHint = useRef(onHiddenResult);
  resultHint.current = onHiddenResult;
  const pendingManual = useRef(false);
  const dismissedRequest = useRef<symbol>();

  const generate = useCallback(async (trigger: "manual" | "auto") => {
    const id = sidRef.current;
    if (!id || pendingManual.current) return;
    const request = seqRef.current = Symbol();
    const current = () => sidRef.current === id && request === seqRef.current;
    const manual = trigger === "manual";
    if (manual) {
      pendingManual.current = true;
      setState(prev => ({ ...prev, loading: true, error: null }));
    }
    try {
      const res = await generateSessionRecap(id, trigger);
      if (!current()) return;
      const closed = dismissedRequest.current === request;
      // Closing a loading-only card must also silence a pending cache hit.
      if (closed && res.recap && (res.cached || !res.ok)) saveDismissal(id, recapVersion(res.recap));
      const dismissedVersion = readDismissal(id);
      const hidden = !!dismissedVersion && (!res.recap || recapVersion(res.recap) === dismissedVersion);
      if (manual && hidden && !closed) resultHint.current(res.outcome);
      setState(prev => ({
        ...prev, loaded: true, loading: false, dismissedVersion,
        recap: res.recap ?? prev.recap,
        expanded: manual ? !hidden : prev.expanded,
        error: manual && !hidden && !closed && (!res.ok || !res.recap) ? (res.outcome || "generation_failed") : null,
      }));
    } catch {
      if (!current()) return;
      const hidden = readDismissal(id);
      if (dismissedRequest.current === request) return;
      if (manual && hidden) resultHint.current("network");
      setState(prev => ({ ...prev, loaded: true, loading: false,
        error: manual && !hidden ? "network" : prev.error }));
    } finally {
      if (current()) pendingManual.current = false;
    }
  }, []);

  // Hydrate the dismissal before the cached response can paint. A later POST
  // supersedes this GET, including after navigating away and back to the same id.
  useEffect(() => {
    const seq = seqRef.current = Symbol();
    autoOpenRef.current = null;
    autoTurnRef.current = "";
    prevRunningRef.current = false;
    pendingManual.current = false;
    if (!sid) {
      setState(EMPTY);
      return;
    }
    setState({ ...EMPTY, forSid: sid, dismissedVersion: readDismissal(sid) });
    const sync = (event: StorageEvent) => {
      if (event.key !== dismissalKey(sid) || !event.newValue) return;
      setState(prev => prev.forSid === sid ? { ...prev, dismissedVersion: event.newValue } : prev);
    };
    window.addEventListener("storage", sync);
    getSessionRecap(sid)
      .then(res => {
        if (seq !== seqRef.current) return;
        setState(prev => ({ ...prev, recap: res.recap ?? null, loaded: true }));
      })
      .catch(() => {
        if (seq === seqRef.current) setState(prev => ({ ...prev, loaded: true }));
      });
    return () => {
      seqRef.current = undefined;
      window.removeEventListener("storage", sync);
    };
  }, [sid]);

  // Auto trigger 1: reopening on a later day than the last recap / activity.
  useEffect(() => {
    if (!sid || state.forSid !== sid || !state.loaded || pendingManual.current || autoOpenRef.current === sid) return;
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
    if (!sid || state.forSid !== sid) return;
    if (pendingManual.current) dismissedRequest.current = seqRef.current;
    const version = state.recap ? recapVersion(state.recap) : null;
    if (version) saveDismissal(sid, version);
    setState(prev => ({ ...prev, expanded: false, error: null, loading: false,
      dismissedVersion: version ?? prev.dismissedVersion }));
  }, [sid, state.forSid, state.recap]);

  // Never expose the previous session's recap during the switch frame.
  const visibleState = state.forSid === sid ? state : EMPTY;
  return { state: visibleState, generateManual, toggle, collapse, dismiss };
}
