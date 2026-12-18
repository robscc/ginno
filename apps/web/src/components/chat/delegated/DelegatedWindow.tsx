"use client";

import { delegationPeer } from "./sessionState";
import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { openSessionSocket } from "@/lib/api/chat";
import { getSession } from "@/lib/api/sessions";
import { parseDelegatedHref, type DelegatedAddress } from "@/lib/delegatedReferences";
import { DelegatedPanel } from "./DelegatedChat";
import { dispatchDelegatedUpdate } from "./delegatedEvents";
import { returnToOwner } from "./delegatedWindows";
import { useDelegatedChat } from "./useDelegatedChat";

function ListeningWindow({ address }: { address: DelegatedAddress }) {
  const [connected, setConnected] = useState(false);
  const [title, setTitle] = useState("");
  const target = useMemo(() => ({ id: address.mandate_id, source: address.source }), [address]);
  const surface = useDelegatedChat(address, connected, target);

  useEffect(() => {
    let socket: WebSocket | undefined;
    let retry: number | undefined;
    let disposed = false;
    function connect() {
      socket = openSessionSocket(encodeURIComponent(address.session_id));
      socket.onopen = () => setConnected(true);
      socket.onmessage = ({ data }) => {
        try {
          const frame = JSON.parse(data);
          if (frame?.type === "delegated_chat.updated" || frame?.event === "delegated_chat.updated") {
            if (frame.mandate_id === address.mandate_id) dispatchDelegatedUpdate(address.session_id, frame);
          }
        } catch { /* unrelated session traffic */ }
      };
      socket.onclose = () => {
        if (disposed) return;
        setConnected(false);
        retry = window.setTimeout(connect, 3000);
      };
    }
    connect();
    void getSession(address.session_id).then((session) => {
      if (!disposed && session.id === address.session_id && (session.project_slug ?? "default") === address.project_slug) {
        setTitle(session.title);
      }
    }).catch(() => {});
    return () => {
      disposed = true;
      window.clearTimeout(retry);
      if (socket) { socket.onclose = null; socket.close(); }
    };
  }, [address]);

  const current = surface.state.mandates.find((entry) => entry.id === address.mandate_id);
  const t = useTranslations("delegatedChat");
  useEffect(() => {
    document.title = `${current ? t("windowTitle", { peer: delegationPeer(current) }) : t("mandates")} · GinnoWork`;
  }, [current, t]);
  return <DelegatedPanel surface={surface} ownerTitle={title} detached
    onQuote={(source) => returnToOwner({ address: source, action: "quote" })} />;
}

export function DelegatedWindow() {
  const t = useTranslations("delegatedChat");
  const [address, setAddress] = useState<DelegatedAddress | null>();
  useEffect(() => {
    setAddress(parseDelegatedHref(window.location.pathname + window.location.search) ?? null);
  }, []);
  if (!address) return <p className="p-4 text-sm text-muted">{t(address === null ? "sourceUnavailable" : "loadingMandates")}</p>;
  return <ListeningWindow address={address} />;
}
