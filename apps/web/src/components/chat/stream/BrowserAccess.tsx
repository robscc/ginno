"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { BASE, H } from "@/lib/api/core";
import { handOverFromChat, hasEmbeddedBrowser } from "@/lib/embeddedBrowser";
import { BrowserPreferences } from "./BrowserPreferences";
import { Impact } from "../blocks/ActionNotice";

type Resource = { resource: string; generation: string; session: boolean; decision: "allow" | "deny" | "ask" };
type Operation = { tool: string; tab_id?: number; action?: string };
type Card = Operation & { takeover?: boolean; revision?: string; session_id: string; request_id: string; operations?: Operation[]; expired?: boolean;
  resources: string[]; missing: string[]; expires_in: number };
type Access = { wait_id?: string; busy?: boolean; pending: Card[]; resources: Resource[] };
const button = "min-h-10 rounded-lg border border-line2 bg-card px-3 text-body text-txt hover:bg-hover focus-visible:ring-2 focus-visible:ring-violet disabled:opacity-50";
const openEvent = "ginno:browser-access";

// AppShell keeps the chat and its local WebSocket mounted on the Connectors route.
export function BrowserAccessLink({ sid, connector = false, beforeOpen }: { sid?: string | null; connector?: boolean; beforeOpen?: () => void }) {
  const t = useTranslations("chat.browserAccess");
  const router = useRouter();
  return <button type="button" disabled={!sid} className="rounded-md px-2 py-1 text-xs text-muted hover:text-txt focus-visible:ring-2 focus-visible:ring-violet"
    onClick={() => {
      beforeOpen?.(); // Return focus to the persistent trigger before the panel records it.
      if (connector) router.push("/");
      window.dispatchEvent(new CustomEvent(openEvent, { detail: sid }));
    }}>
    {!sid ? (t("openLocal"))
      : connector ? (t("manageCurrent"))
      : (t("title"))}
  </button>;
}

export function BrowserAccess({ sid, running, parked, hasDraft, draft, waitId, onResolved }: {
  onResolved: (sid: string, waitId: string) => void;
  waitId?: string; sid: string; running: boolean; parked: boolean; hasDraft: boolean; draft: (text: string) => void;
}) {
  const t = useTranslations("chat.browserAccess");
  const [view, setView] = useState<Access>();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [updated, setUpdated] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const focus = useRef(false);
  const posting = useRef(false);
  const revision = useRef(0);
  const [refresh, setRefresh] = useState(0);
  const [transferring, setTransferring] = useState(false);
  const [transferFailed, setTransferFailed] = useState(false);
  const transfer = useRef<AbortController | null>(null);
  useEffect(() => () => { transfer.current?.abort(); }, [sid, waitId]);
  const request = useCallback(async (method: "list" | "manage" | "decide", body?: Record<string, string>) => {
    if (posting.current) return;
    posting.current = method !== "list";
    const current = ++revision.current;
    setBusy(true);
    setError(false);
    setUpdated(false);
    try {
      const response = await fetch(`${BASE}/sessions/${encodeURIComponent(sid)}/cua-access/${method}`, {
        method: "POST", headers: { ...H, "X-Cua-Session": sid }, body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error();
      const next: Access = await response.json();
      if (current !== revision.current) return;
      if (body?.decision === "takeover" && waitId && next.wait_id === waitId) setTransferFailed(true);
      if (waitId && next.wait_id !== waitId) {
        setView(undefined);
        setOpen(false);
        onResolved(sid, waitId);
        return true;
      }
      setRefresh(n => n + 1);
      const pending = next.pending.filter(c => c.session_id === sid);
      setView({ ...next, pending });
      if (pending.length) setOpen(true);
      if (body && !waitId) {
        focus.current = true;
        setUpdated(true);
      }
    } catch {
      if (current === revision.current) {
        setView(undefined);
        setError(true);
      }
    } finally {
      if (current === revision.current) {
        posting.current = false;
        setBusy(false);
      }
    }
  }, [sid, waitId, onResolved]);

  useEffect(() => {
    if (waitId) setOpen(true);
    if (!running || waitId) void request("list");
  }, [request, running, waitId]);
  useEffect(() => {
    const show = (event: Event) => {
      if ((event as CustomEvent).detail !== sid) return;
      previous.current = document.activeElement as HTMLElement;
      focus.current = true;
      setOpen(true);
      void request("list");
    };
    window.addEventListener(openEvent, show);
    return () => window.removeEventListener(openEvent, show);
  }, [sid, request]);
  useEffect(() => {
    if (!parked && open && focus.current && !busy) {
      heading.current?.focus();
      focus.current = false;
    }
  }, [busy, open, parked]);
  useEffect(() => {
    if (!view?.pending.length || (!view.busy && view.pending.every(c => c.expired))) return;
    const timeout = window.setTimeout(() => void request("list"),
      view.busy ? 2000 : 1000 * (1 + Math.min(...view.pending.map(c => c.expires_in))));
    return () => window.clearTimeout(timeout);
  }, [view, request]);

  if (!open || (parked && !waitId)) return null;
  const waiting = waitId ? view?.busy : running;
  function close() {
    if (waitId) return;
    setOpen(false);
    previous.current?.focus();
  }
  const takeover = waitId && view?.wait_id === waitId && view.pending.length === 1
    && view.pending[0].takeover ? view.pending[0] : undefined;
  if (takeover) {
    const accept = async (event: React.MouseEvent<HTMLButtonElement>) => {
      if (!event.isTrusted || transfer.current || busy || waiting || takeover.expired) return;
      const abort = new AbortController();
      transfer.current = abort;
      setTransferring(true);
      setTransferFailed(false);
      try {
        const release = await handOverFromChat(event.nativeEvent, sid, takeover.revision ?? "",
          { request: takeover.request_id }, abort.signal);
        if (abort.signal.aborted || !await request("decide", { request_id: takeover.request_id, decision: "takeover" })) release();
      } catch { setTransferFailed(true); } finally {
        transfer.current = null;
        setTransferring(false);
      }
    };
    return <section data-browser-access={sid} data-browser-takeover="" data-operation-state="waiting"
      aria-labelledby="browser-control-title" aria-busy={busy || transferring}
      className="mx-auto mb-2 w-full min-w-0 max-w-3xl shrink-0 rounded-xl border border-violet/40 bg-card p-3 text-body leading-5 text-txt">
      <h3 id="browser-control-title" className="font-semibold">{t("takeoverTitle")}</h3>
      <p className="mt-1 text-muted">{t("takeoverScope")}</p>
      {transferFailed && <p role="alert">{t("takeoverFailed")}</p>}
      {!hasEmbeddedBrowser && <p role="status">{t("desktopOnly")}</p>}
      {takeover.expired && <p role="status">{t("expired")}</p>}
      <div className="mt-2 flex flex-wrap gap-2">
        {takeover.expired ? <button type="button" className={button} disabled={busy || transferring}
          onClick={() => void request("decide", { request_id: takeover.request_id, decision: "recheck" })}>{t("recheck")}</button>
        : <button type="button" className={`${button} font-medium text-violet`} disabled={!hasEmbeddedBrowser || busy || waiting || transferring}
          onClick={accept}>{t(transferring ? "takingOver" : "allowTakeover")}</button>}
        <button type="button" className={button} disabled={busy || transferring}
          onClick={() => void request("decide", { request_id: takeover.request_id, decision: "cancel" })}>{t("noTakeover")}</button>
      </div>
    </section>;
  }
  const label = {
    allow: t("alwaysAllow"), deny: t("alwaysDeny"),
    session: t("allowSession"), ask: t("clearRule"),
    revoke: t("revoke"), cancel: t("reject"), recheck: t("recheck"),
  };
  const control = (decision: keyof typeof label, target: Card | Resource) => {
    const immediate = decision === "deny" || decision === "revoke" || decision === "cancel";
    return <button type="button" className={button} disabled={busy || (waiting && !immediate)}
      onClick={() => "request_id" in target
        ? void request("decide", { request_id: target.request_id, decision })
        : void request("manage", { resource: target.resource, generation: target.generation, decision })}>
      {decision === "ask" && !('request_id' in target) && !target.session ? (t("askAgain")) : label[decision]}
    </button>;
  };
  return <section data-browser-access={sid} aria-labelledby="access-heading" aria-busy={busy}
    onKeyDown={e => { if (e.key === "Escape") { e.stopPropagation(); close(); } }}
    className="mx-auto mb-2 max-h-[42vh] w-full max-w-3xl shrink-0 overflow-y-auto rounded-xl border border-line bg-card p-3 text-body leading-5 text-txt [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-center gap-2">
      <h3 id="access-heading" ref={heading} tabIndex={-1} className="mr-auto text-sm font-semibold focus-visible:ring-2 focus-visible:ring-violet">
        {t("title")}
      </h3>
      <button type="button" className={button} disabled={busy} onClick={() => void request("list")}>{t("refresh")}</button>
      {!waitId && <button type="button" className={button} onClick={close}>{t("close")}</button>}
    </div>
    {!waitId && view && <BrowserPreferences sid={sid} disabled={busy || !!waiting || !!view.pending.length} refresh={refresh} onOpen={close} />}
    <p>{t("scope")} · <code>{sid}</code></p>
    <p>{t("explanation")}</p>
    {waitId && <p role="status">{t("resume")}</p>}
    {waiting && <p role="status">{t("waiting")}</p>}
    {error && <p role="alert">{waitId ? t("changed") : t("unknown")}</p>}
    <p role="status">{busy ? (t("checking")) : updated ? t("updated") : null}</p>
    {view?.wait_id === waitId && view?.pending.map(card => <article key={card.request_id} className="mt-2 border-t border-line pt-2">
      {(card.operations ?? [card]).map((op, index) => <div key={index}>
        <strong>{t("requested")} · {op.tool} {op.action} {op.tab_id != null && `#${op.tab_id}`}</strong>
        <Impact name={op.tool} action={op.action} />
      </div>)}
      {card.resources.map(key => <div key={key}>
        {key.includes("|") ? t("site") : t("connection")} · {card.missing.includes(key) ? t("grant") : t("existing")} · <code dir="ltr">{key}</code>
      </div>)}
      {card.expired && <p role="status">{t("expired")}</p>}
      <div className="mt-2 flex flex-wrap gap-2">
        {card.expired ? control("recheck", card) : <>{control("session", card)}{control("allow", card)}</>}
        {control(waitId ? "cancel" : "deny", card)}
      </div>
    </article>)}
    {view && !view.pending.length && <p>{t("empty")}</p>}
    {!waitId && view && <button type="button" className={`${button} my-2`} disabled={running || busy || hasDraft} onClick={() => {
      setOpen(false);
      draft(t("inspectPrompt"));
    }}>{t("draftCheck")}</button>}
    {!waitId && view && hasDraft && <p>{t("keepDraft")}</p>}
    {!waitId && view?.resources.map(row => <article key={row.resource} className="mt-2 border-t border-line pt-2">
      <code dir="ltr">{row.resource}</code>
      <p>{row.decision !== "ask" && label[row.decision]} {row.session && label.session}</p>
      <div className="mt-1 flex flex-wrap gap-2">
        {row.session && control("revoke", row)}
        {row.decision !== "ask" && control("ask", row)}
        {row.decision !== "allow" && control("allow", row)}
        {row.decision !== "deny" && control("deny", row)}
      </div>
    </article>)}
  </section>;
}
