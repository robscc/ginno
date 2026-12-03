import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { SessionMeta } from "@/lib/types";
import { subscribeDelegatedUpdates } from "./delegatedEvents";
import { DelegatedSessionState, EMPTY_DELEGATED_STATE } from "./sessionState";

const empty = () => EMPTY_DELEGATED_STATE;
const subscribeEmpty = () => () => {};

export function useDelegatedChat(session: SessionMeta | null, connected: boolean) {
  const sessionId = session && (!session.type || session.type === "main") && !session.channel
    && !session.remote_peer && !session.parent_session_id && !session.workflow_id ? session.id : null;
  const project = session?.project_slug ?? "default";
  const client = useMemo(() => sessionId ? new DelegatedSessionState({ session_id: sessionId, project_slug: project }) : null,
    [sessionId, project]);
  const state = useSyncExternalStore(client?.subscribe ?? subscribeEmpty, client?.get ?? empty, empty);
  type Target = { id: string } | "create";
  const trigger = useRef<HTMLElement | null>(null);
  const [view, setView] = useState<{ client: DelegatedSessionState; target: Target } | null>(null);
  const target = view?.client === client ? view?.target ?? null : null;

  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const unsubscribe = subscribeDelegatedUpdates((update) => {
      if (update.session_id === client.host.session_id && update.project_slug === client.host.project_slug) {
        void client.refresh(controller.signal, update.mandate_id);
      }
    });
    void client.refresh(controller.signal, undefined, true);
    return () => {
      unsubscribe();
      controller.abort();
    };
  }, [client, connected]);

  function open(target: Target, source?: HTMLElement) {
    if (!client) return;
    if (source) trigger.current = source;
    setView({ client, target });
  }
  function close() {
    const source = trigger.current;
    setView(null);
    requestAnimationFrame(() => {
      if (source?.isConnected) source.focus({ preventScroll: true });
    });
  }
  return { client, state, target, open, close };
}
