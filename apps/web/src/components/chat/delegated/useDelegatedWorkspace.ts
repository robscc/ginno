import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import type { SessionMeta } from "@/lib/types";
import {
  DELEGATED_LINK_EVENT, MAX_DELEGATED_QUOTES, delegatedHref, delegatedSource,
  parseDelegatedHref, sameDelegatedHost, type DelegatedAddress, type DelegatedQuote,
} from "@/lib/delegatedReferences";
import { pushNotice } from "@/lib/notice";
import { delegatedHost, useDelegatedChat } from "./useDelegatedChat";
import { listenForOwnerRequests, ownerRequestFromUrl, type OwnerRequest } from "./delegatedWindows";

const noQuotes: readonly DelegatedQuote[] = [];
const hostKey = ({ project_slug, session_id }: { project_slug: string; session_id: string }) => JSON.stringify([project_slug, session_id]);

export function useDelegatedWorkspace({ session, sessions, ready, visible, connected, selectSession }: {
  session: SessionMeta | null;
  sessions: SessionMeta[];
  ready: boolean;
  visible: boolean;
  connected: boolean;
  selectSession: (sessionId: string) => void;
}) {
  const t = useTranslations("delegatedChat");
  const host = delegatedHost(session);
  const hostRef = useRef(host);
  hostRef.current = host;
  const surface = useDelegatedChat(host, connected);
  const { client, open, close } = surface;
  const [request, setRequest] = useState<OwnerRequest | null>(null);
  const [drafts, setDrafts] = useState<Record<string, readonly DelegatedQuote[]>>({});
  const [focusComposer, setFocusComposer] = useState(0);
  const requestedNavigation = useRef<OwnerRequest | null>(null);
  const latestDrafts = useRef(drafts);
  latestDrafts.current = drafts;
  const sessionId = session?.id;
  const key = host && hostKey(host);

  useEffect(() => {
    if (window.location.pathname === "/pin") return;
    const fromUrl = ownerRequestFromUrl();
    if (fromUrl) setRequest(fromUrl);
    const openLink = (event: Event) => {
      const address = parseDelegatedHref((event as CustomEvent<string>).detail);
      if (address && sameDelegatedHost(hostRef.current ?? undefined, address)) setRequest({ address, action: "open" });
    };
    const unsubscribe = listenForOwnerRequests(setRequest);
    window.addEventListener(DELEGATED_LINK_EVENT, openLink);
    return () => {
      window.removeEventListener(DELEGATED_LINK_EVENT, openLink);
      unsubscribe();
    };
  }, []);

  useEffect(() => {
    if (!request || !ready) return;
    const { address, action } = request;
    const target = sessions.find((entry) => entry.id === address.session_id);
    if (!target || !sameDelegatedHost(delegatedHost(target) ?? undefined, address)) {
      pushNotice("warn", t("sourceUnavailable"), { inbox: false });
      setRequest(null);
      return;
    }
    if (!client || !sameDelegatedHost(client.host, address) || !visible) {
      if (requestedNavigation.current !== request) {
        requestedNavigation.current = request;
        selectSession(address.session_id);
      } else if (visible && sessionId && sessionId !== address.session_id) {
        setRequest(null);
      }
      return;
    }
    const controller = new AbortController();
    void (async () => {
      const found = await client.refresh(controller.signal, address.mandate_id, action === "open");
      if (controller.signal.aborted) return;
      const snapshot = found ? client.get().mandates.find((item) => item.id === address.mandate_id) : undefined;
      if (action === "open" && snapshot) {
        open({ id: snapshot.id, source: address.source });
      } else if (action === "quote" && snapshot) {
        const quote = delegatedSource(snapshot, address.source);
        const ownerKey = hostKey(address);
        const items = latestDrafts.current[ownerKey] ?? noQuotes;
        if (!quote) {
          pushNotice("warn", t("sourceUnavailable"), { inbox: false });
        } else if (!items.some((item) => delegatedHref(item) === delegatedHref(quote)) && items.length >= MAX_DELEGATED_QUOTES) {
          pushNotice("info", t("quoteLimit", { count: MAX_DELEGATED_QUOTES }), { inbox: false });
        } else {
          setDrafts((current) => (current[ownerKey] ?? noQuotes).some((item) => delegatedHref(item) === delegatedHref(quote))
            ? current : { ...current, [ownerKey]: [...(current[ownerKey] ?? noQuotes), quote] });
          close(false);
          setFocusComposer((value) => value + 1);
        }
      } else {
        pushNotice("warn", t("sourceUnavailable"), { inbox: false });
      }
      setRequest((current) => current === request ? null : current);
    })();
    return () => controller.abort();
  }, [request, ready, sessions, client, visible, open, close, selectSession, sessionId, t]);

  const quote = useCallback((address: DelegatedAddress) => setRequest({ address, action: "quote" }), []);
  function removeQuote(address: DelegatedAddress) {
    if (!key) return;
    setDrafts((current) => ({ ...current, [key]: (current[key] ?? noQuotes).filter((item) => delegatedHref(item) !== delegatedHref(address)) }));
  }
  function clearQuotes() {
    if (!key) return;
    setDrafts((current) => { const next = { ...current }; delete next[key]; return next; });
  }
  return { surface, quote, quotes: key ? drafts[key] ?? noQuotes : noQuotes, removeQuote, clearQuotes, focusComposer };
}
