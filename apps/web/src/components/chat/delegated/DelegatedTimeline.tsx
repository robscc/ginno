"use client";

import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedSource, type DelegatedAddress } from "@/lib/delegatedReferences";
import { parseDelegatedTool, projectDelegatedTimeline } from "./timeline";

const plain = "whitespace-pre-wrap break-words [overflow-wrap:anywhere]";
const section = "rounded-lg border border-line bg-card p-3";
const assistant = "ml-auto w-fit max-w-[94%] min-w-0 rounded-2xl rounded-tr-md border border-violet/25 bg-violet/10 px-3 py-2.5";

function ProcessStep({ event, byRef }: { event: DelegatedEvent; byRef: Map<string, DelegatedEvent> }) {
  const t = useTranslations("delegatedChat");
  const label = event.kind === "receipt" && (event.status === "unknown" || event.status === "failed_before_accept")
    ? `event.${event.status}` : `event.${event.kind}`;
  const translate = t as (key: string) => string;
  const has = t.has as (key: string) => boolean;
  const refs = [...new Set([...(event.ref_ids ?? []), ...(event.evidence ?? [])])];
  const sources = refs.flatMap((key) => {
    const source = byRef.get(key);
    if (!source || source === event) return [];
    const tool = parseDelegatedTool(source);
    return [{ key, text: tool?.path ?? source.text }];
  });
  const tool = parseDelegatedTool(event);
  return <li className="grid gap-0.5">
    <span className="font-medium text-muted">{has(label) ? translate(label) : t("event.operation")}</span>
    {tool ? <>
      <p className={`${plain} text-txt`}><code>{tool.tool}</code>{tool.path ? ` · ${tool.path}` : ""}</p>
      {tool.error && <p className={`${plain} text-red`}>{tool.error}</p>}
      {tool.text && <details>
        <summary className="cursor-pointer text-muted">{t("toolResult")}</summary>
        <pre className={`${plain} mt-1 max-h-32 overflow-auto rounded bg-card/70 p-2 text-txt`}>{tool.text}</pre>
      </details>}
    </> : <p className={`${plain} text-txt`}>{event.text}</p>}
    {event.basis && <p className={`${plain} text-muted`}>{event.basis}</p>}
    {!!sources.length && <details>
      <summary className="cursor-pointer text-muted">{t("sources")}</summary>
      <ul className="mt-1 grid gap-1 border-l border-line pl-2 text-muted">
        {sources.map(({ key, text }) => <li key={key} className={plain}>{text}</li>)}
      </ul>
    </details>}
  </li>;
}

function Process({ events, byRef, showEmpty = false }: {
  events: DelegatedEvent[]; byRef: Map<string, DelegatedEvent>; showEmpty?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  if (!events.length && !showEmpty) return null;
  return <details open className="mt-2 border-t border-line/70 pt-1.5 text-xs">
    <summary className="cursor-pointer font-medium text-muted">{t("replyProcess")}</summary>
    {events.length ? <ol className="mt-1.5 grid gap-2.5 border-l border-line pl-2.5">
      {events.map((event) => <ProcessStep key={event.seq} event={event} byRef={byRef} />)}
    </ol> : <p className="mt-1 text-muted">{t("noReplyProcess")}</p>}
  </details>;
}

export function DelegatedTimeline({ snapshot, candidate, onQuote, onPin, pending }: {
  snapshot: DelegatedSnapshot; candidate?: ReactNode; onQuote: (address: DelegatedAddress) => void;
  onPin?: (seq: number) => void; pending?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const active = snapshot.phase === "preparing" || snapshot.phase === "running";
  const { external, local, byRef, replies, current } = projectDelegatedTimeline(snapshot.events,
    candidate ? snapshot.draft : null, active ? snapshot.active_turn_id : null, snapshot.pending_delivery?.send_key);
  return <>
    <section className={`${section} grid gap-2.5`} aria-label={t("external")}>
      <h3 className="text-sm font-medium text-txt">{t("external")}</h3>
      {external.length || candidate || active ? <ol className="grid gap-2.5">
        {external.map((event) => {
          const incoming = event.kind === "incoming";
          const ai = event.kind === "outgoing";
          const author = ai ? t("aiSender") : incoming ? snapshot.peer_label : t("event.self");
          const decoration = incoming ? "mr-auto rounded-tl-md" : "ml-auto rounded-tr-md";
          return <li key={event.seq} tabIndex={-1} data-delegated-source={event.seq}
            data-delegated-bubble={ai ? "assistant" : incoming ? "peer" : "self"}
            className={ai ? assistant : `${decoration} w-fit max-w-[88%] min-w-0 rounded-2xl bg-card2 px-3 py-2.5`}>
            <p className="flex flex-wrap items-baseline gap-x-2 text-xs font-medium text-muted">
              {author}
              {ai && <span className="font-normal text-faint">{t(event.status === "owner_verified_sent" ? "event.owner_verified_sent" : "sent")}</span>}
            </p>
            <p className={`${plain} mt-0.5 text-sm text-txt`}>{event.text}</p>
            {ai && <Process events={replies.get(event.seq) ?? []} byRef={byRef} showEmpty />}
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
              <button type="button" className="text-xs text-violet hover:underline" onClick={() => {
                const source = delegatedSource(snapshot, event.seq);
                if (source) onQuote(source);
              }}>{t("quoteToSession")}</button>
              {onPin && <button type="button" className="text-xs text-violet hover:underline disabled:text-muted"
                disabled={pending || snapshot.feedback?.highlights.some((report) => report.refs.includes(String(event.seq)))}
                onClick={() => onPin(event.seq)}>{t(snapshot.feedback?.highlights.some((report) => report.refs.includes(String(event.seq)))
                  ? "feedback.pinned" : "feedback.pin")}</button>}
            </div>
          </li>;
        })}
        {(candidate || active) && <li className={assistant} data-delegated-bubble="candidate">
          {candidate ?? <p className="text-sm font-medium text-txt">{t(snapshot.phase === "preparing" ? "phase.preparing" : "phase.running")}</p>}
          <Process events={current} byRef={byRef} />
        </li>}
      </ol> : <p className="text-xs text-muted">{t("noExternal")}</p>}
    </section>
    {!!local.length && <details className={section}>
      <summary className="cursor-pointer text-sm font-medium text-txt">{t("localExecution", { count: local.length })}</summary>
      <ol className="mt-2 grid gap-2.5 text-xs">
        {local.map((event) => <ProcessStep key={event.seq} event={event} byRef={byRef} />)}
      </ol>
    </details>}
  </>;
}
