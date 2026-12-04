import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { SessionMeta } from "@/lib/types";
import type { DelegatedHost } from "@/lib/api/delegatedChat";
import type { DelegatedAddress } from "@/lib/delegatedReferences";
import { subscribeDelegatedUpdates } from "./delegatedEvents";
import { DelegatedSessionState, EMPTY_DELEGATED_STATE } from "./sessionState";

const empty = () => EMPTY_DELEGATED_STATE;
const subscribeEmpty = () => () => {};
export type DelegatedTarget = "list" | "create" | { id: string; source?: DelegatedAddress["source"] };

export function delegatedHost(session: SessionMeta | null): DelegatedHost | null {
  return session && (!session.type || session.type === "main") && !session.channel && !session.archived
    && !session.remote_peer && !session.parent_session_id && !session.workflow_id
    ? { session_id: session.id, project_slug: session.project_slug ?? "default" } : null;
}

export function useDelegatedChat(host: DelegatedHost | null, connected: boolean, initial?: DelegatedTarget) {
  const { session_id, project_slug } = host ?? {};
  const client = useMemo(() => session_id && project_slug ? new DelegatedSessionState({ session_id, project_slug }) : null,
    [session_id, project_slug]);
  const state = useSyncExternalStore(client?.subscribe ?? subscribeEmpty, client?.get ?? empty, empty);
  const trigger = useRef<HTMLElement | null>(null);
  const [view, setView] = useState<{ client: DelegatedSessionState; target: DelegatedTarget } | null>(null);
  const target = view?.client === client ? view?.target ?? null : initial ?? null;

  useEffect(() => {
    setView((current) => current?.client !== client ? null : current);
    if (!client) return;
    const controller = new AbortController();
    const refresh = () => void client.refresh(controller.signal, typeof initial === "object" ? initial.id : undefined, true);
    const unsubscribe = subscribeDelegatedUpdates((update) => {
      if (update.session_id === session_id && update.project_slug === project_slug) {
        if (typeof initial !== "object" || update.mandate_id === initial.id) void client.refresh(controller.signal, update.mandate_id);
      }
    });
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      unsubscribe();
      controller.abort();
    };
  }, [client, connected, session_id, project_slug, initial]);

  const open = useCallback((next: DelegatedTarget, source?: HTMLElement) => {
    if (!client) return;
    if (source) trigger.current = source;
    setView({ client, target: next });
  }, [client]);
  const close = useCallback((restoreFocus = true) => {
    const source = trigger.current;
    trigger.current = null;
    setView(null);
    if (restoreFocus) requestAnimationFrame(() => {
      if (source?.isConnected) source.focus({ preventScroll: true });
    });
  }, []);
  return { client, state, target, open, close };
}
