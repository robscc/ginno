"use client";

/**
 * Cross-session delegated-chat inbox store (feat/delegated-inbox).
 *
 * One module-level instance so the sidebar badge and the inbox page read the same list.
 * Refresh triggers — and nothing else:
 *   • first subscriber mounts (once per page load / route entry);
 *   • a `delegated_chat.updated` event reaches this window (any session socket, via
 *     delegatedEvents.ts — the same channel the session panel uses);
 *   • the window regains focus (same rule as the sidebar session list).
 * There is deliberately no interval here: a quiet inbox costs zero requests.
 */

import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { listDelegatedInbox, type DelegatedInboxItem } from "@/lib/api/delegatedChat";
import { subscribeDelegatedUpdates } from "./delegatedEvents";

export interface DelegatedInboxState {
  loaded: boolean;
  /** `null` while the first load is still in flight or after a failed load with nothing to show. */
  items: DelegatedInboxItem[] | null;
  error: string | null;
}

export type InboxFetcher = (project: string) => Promise<{ items: DelegatedInboxItem[] }>;

const EMPTY: DelegatedInboxState = { loaded: false, items: null, error: null };

/** Count behind the sidebar badge: rows the server filed under `action`. 0 → no badge. */
export function delegatedInboxBadge(items: DelegatedInboxItem[] | null | undefined) {
  return (items ?? []).filter((item) => item.bucket === "action").length;
}

/** DOM-free core so the refresh rules are unit-testable in the node vitest environment. */
export function createInboxStore(fetcher: InboxFetcher, hooks: {
  onFocus: (run: () => void) => () => void;
  onUpdate: (run: (project: string) => void) => () => void;
}) {
  const listeners = new Set<() => void>();
  const cache = new Map<string, DelegatedInboxState>();
  const inFlight = new Map<string, Promise<void>>();
  /** Projects any subscriber asked for; `delegated_chat.updated` only refreshes these. */
  const watched = new Set<string>();
  let unhook: Array<() => void> = [];

  function publish(project: string, state: DelegatedInboxState) {
    cache.set(project, state);
    listeners.forEach((listener) => listener());
  }

  async function refresh(project: string, options: { force?: boolean } = {}) {
    const running = inFlight.get(project);
    if (running) {
      // An update that lands mid-flight may be newer than the response on its way back: run once more after it.
      if (!options.force) return running;
      await running.catch(() => {});
      if (inFlight.has(project)) return inFlight.get(project);
    } else if (!options.force && cache.get(project)?.loaded) return;
    watched.add(project);
    const previous = cache.get(project);
    const request = (async () => {
      try {
        const { items } = await fetcher(project);
        publish(project, { loaded: true, items, error: null });
      } catch (error) {
        // Keep the previous rows on a failed refresh; only surface the error.
        publish(project, { loaded: true, items: previous?.items ?? null,
          error: error instanceof Error ? error.message : String(error) });
      } finally {
        inFlight.delete(project);
      }
    })();
    inFlight.set(project, request);
    return request;
  }

  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    if (listeners.size === 1) {
      // Hooks are attached once for the whole store, while anyone is listening.
      unhook = [
        hooks.onFocus(() => { for (const p of watched) void refresh(p, { force: true }); }),
        hooks.onUpdate((p) => { if (watched.has(p)) void refresh(p, { force: true }); }),
      ];
    }
    return () => {
      listeners.delete(listener);
      if (listeners.size === 0) { unhook.forEach((off) => off()); unhook = []; }
    };
  };

  return {
    subscribe,
    // Same object until the first publish: useSyncExternalStore loops on a fresh object per call.
    get: (project: string) => cache.get(project) ?? EMPTY,
    refresh,
    /** For tests: whether any request is on its way for `project`. */
    pending: (project: string) => inFlight.has(project),
  };
}

const store = createInboxStore(listDelegatedInbox, {
  onFocus: (run) => { window.addEventListener("focus", run); return () => window.removeEventListener("focus", run); },
  onUpdate: (run) => subscribeDelegatedUpdates((update) => run(update.project_slug)),
});

export function useDelegatedInbox(project: string | null) {
  const key = project ?? "";
  const state = useSyncExternalStore(store.subscribe, () => (key ? store.get(key) : EMPTY), () => EMPTY);
  // First mount (and a project change) reads once; afterwards only events / focus re-read.
  useEffect(() => { if (key) void store.refresh(key); }, [key]);
  const refresh = useCallback(() => (key ? store.refresh(key, { force: true }) : undefined), [key]);
  return useMemo(() => ({ ...state, refresh, badge: delegatedInboxBadge(state.items) }), [state, refresh]);
}
