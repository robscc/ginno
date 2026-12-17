"use client";

import { useState, type ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import { Bot, Lock, Send, User, UserRound } from "lucide-react";
import type { DelegatedEvent, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { delegatedSource, type DelegatedAddress } from "@/lib/delegatedReferences";
import { parseDelegatedTool, projectDelegatedTimeline } from "./timeline";
import { delegatedChatRows, delegatedEventStamp, delegatedSendState } from "./observeModel";
import { DelegatedBubbleMenu, DelegatedBubbleMenuItem } from "./DelegatedBubbleMenu";
import { DelegatedDecisionHandled } from "./DelegatedDecisionCard";
import { contactAt, displayPeer, pendingDeliveries } from "./sessionState";
import styles from "./delegated.module.css";

const plain = "whitespace-pre-wrap break-words [overflow-wrap:anywhere]";
const section = "rounded-lg border border-line bg-card p-3";
const wide = "ml-auto w-fit max-w-[88%] min-w-0";
const toggle = "rounded px-1.5 py-0.5 text-xs text-muted hover:bg-hover hover:text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet";

export function ProcessStep({ event, byRef, peer }: { peer?: string; event: DelegatedEvent; byRef: Map<string, DelegatedEvent> }) {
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
    <span className="font-medium text-muted">{has(label) ? translate(label) : t("event.operation")}{peer && ` · ${peer}`}</span>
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

/** Processing records (model reasoning, tools, send requests/receipts). The caller
 *  renders it only after the user opens "Details" for that message. */
export function Process({ events, byRef, peerName, showEmpty = false }: {
  peerName?: (event: DelegatedEvent) => string;
  events: DelegatedEvent[]; byRef: Map<string, DelegatedEvent>; showEmpty?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  if (!events.length && !showEmpty) return null;
  return <div className="mt-1.5 border-l border-line pl-2.5 text-xs" aria-label={t("replyProcess")} data-delegated-process>
    <p className="font-medium text-muted">{t("replyProcess")}</p>
    {events.length ? <ol className="mt-1.5 grid gap-2.5">
      {events.map((event) => <ProcessStep key={event.seq} event={event} byRef={byRef} peer={event.contact == null ? undefined : peerName?.(event)} />)}
    </ol> : <p className="mt-1 text-muted">{t("noReplyProcess")}</p>}
  </div>;
}

function Stamp({ event }: { event: DelegatedEvent }) {
  const locale = useLocale();
  // The intl provider is pinned to UTC for deterministic prerender; chat stamps are local
  // times, so they are formatted in the browser's zone (same rule as TasksOverviewPanel).
  const stamp = delegatedEventStamp(event, Date.now(), locale);
  return <span className="font-normal text-faint" data-delegated-stamp={stamp.startsWith("#") ? "seq" : /^\d{1,2}:\d{2}$/.test(stamp) ? "time" : "date"}>{stamp}</span>;
}

function BubbleMenu({ snapshot, seq, onQuote, onPin, pinLabel, pinDisabled }: {
  snapshot: DelegatedSnapshot; seq: number; onQuote: (address: DelegatedAddress) => void;
  onPin?: () => void; pinLabel?: string; pinDisabled?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  return <DelegatedBubbleMenu label={t("observe.messageMenu")}>
    <DelegatedBubbleMenuItem onClick={() => {
      const source = delegatedSource(snapshot, seq);
      if (source) onQuote(source);
    }}>{t("quoteToSession")}</DelegatedBubbleMenuItem>
    {onPin && <DelegatedBubbleMenuItem disabled={pinDisabled} onClick={onPin}>{pinLabel}</DelegatedBubbleMenuItem>}
  </DelegatedBubbleMenu>;
}

export function DelegatedTimeline({ snapshot, candidate, onQuote, onPin, pending, slots, idleText }: {
  snapshot: DelegatedSnapshot; candidate?: ReactNode; onQuote: (address: DelegatedAddress) => void;
  onPin?: (seq: number) => void; pending?: boolean; slots?: { seq: number; node: ReactNode }[];
  /** State line shown as the last chat row while Ginno waits (e.g. "正在等待对方回复…"). */
  idleText?: string;
}) {
  const t = useTranslations("delegatedChat");
  const [open, setOpen] = useState<ReadonlySet<number>>(new Set());
  const active = snapshot.phase === "preparing" || snapshot.phase === "running";
  const { external, local, byRef, replies, current } = projectDelegatedTimeline(snapshot.events,
    candidate ? snapshot.draft : null, active ? snapshot.active_turn_id : null, pendingDeliveries(snapshot)[0]?.delivery.send_key);
  const { rows, local: rest } = delegatedChatRows(external, local, replies, snapshot.events);
  // The in-progress turn has no seq of its own; keep its toggle state apart from real rows.
  const pendingSeq = -1;
  const toggleSeq = (seq: number) => setOpen((previous) => {
    const next = new Set(previous);
    if (next.has(seq)) next.delete(seq); else next.add(seq);
    return next;
  });
  const pinned = (seq: number) => snapshot.feedback?.highlights.some((report) => report.refs.includes(String(seq)));
  const orderedSlots = [...(slots ?? [])].sort((left, right) => left.seq - right.seq);
  let slotIndex = 0;
  const insertSlots = (before: number) => {
    const due = [];
    while (slotIndex < orderedSlots.length && orderedSlots[slotIndex].seq < before) due.push(orderedSlots[slotIndex++]);
    return due.map((slot) => <li key={`slot-${slot.seq}`} data-delegated-row data-delegated-slot={slot.seq}
      className="min-w-0">{slot.node}</li>);
  };
  const peerName = (event: DelegatedEvent) => {
    const peer = contactAt(snapshot, event.contact);
    return peer ? displayPeer(snapshot, peer) : t("unknownRecipient");
  };
  const idle = snapshot.phase === "preparing" ? t("phase.preparing") : snapshot.phase === "running" ? t("phase.running")
    : t("observe.waitingPeer");
  const idleRow = idleText ? <li data-delegated-row data-delegated-idle className="mx-auto w-fit rounded-full border border-line px-3 py-1 text-xs text-muted"
    role="status"><span aria-hidden className={`${styles.statusDot} mr-1.5 inline-block align-middle`} data-tone="busy" />{idleText}</li> : null;
  return <>
    <section className={`${section} grid gap-2.5`} aria-label={t("external")}>
      <h3 className="sr-only text-sm font-medium text-txt">{t("external")}</h3>
      {rows.length || candidate || active || !!slots?.length || idleRow ? <ol className="grid gap-2.5">
        {rows.flatMap((row) => [
          ...insertSlots(row.event.seq),
          row.kind === "peer" ? <li key={row.event.seq} tabIndex={-1} data-delegated-row data-delegated-source={row.event.seq}
            data-delegated-bubble="peer" className="mr-auto flex w-fit max-w-[88%] min-w-0 items-start gap-2">
            <span aria-hidden className={`${styles.avatar} flex size-7 shrink-0 items-center justify-center rounded-full text-xs font-semibold`}>
              {peerName(row.event).trim().slice(0, 1) || <User className="size-3.5" />}</span>
            <div className="grid min-w-0 gap-0.5 rounded-2xl rounded-tl-md bg-card2 px-3 py-2">
              <p className="flex flex-wrap items-baseline gap-x-2 text-xs font-medium text-muted">
                {peerName(row.event)}<Stamp event={row.event} />
              </p>
              <p className={`${plain} text-sm text-txt`}>{row.event.text}</p>
              <BubbleMenu snapshot={snapshot} seq={row.event.seq} onQuote={onQuote} onPin={onPin ? () => onPin(row.event.seq) : undefined}
                pinLabel={t(pinned(row.event.seq) ? "feedback.pinned" : "feedback.pin")} pinDisabled={pending || pinned(row.event.seq)} />
            </div>
          </li>
          : row.kind === "assistant" || row.kind === "self" ? (() => {
            // Ginno's reply on the user's behalf, the user's own direct message, or a
            // message the user sent outside Ginno — three visibly different senders.
            const owner = row.kind === "assistant" && row.event.author === "owner";
            const bubble = row.kind === "assistant" && !owner ? styles.bubbleAssistant : owner ? styles.bubbleOwner : "border border-line";
            return <li key={row.event.seq} tabIndex={-1} data-delegated-row data-delegated-source={row.event.seq}
            data-delegated-bubble={row.kind === "assistant" ? "assistant" : "self"} data-delegated-sender={owner ? "owner" : undefined}
            className={`${wide} grid gap-1`} data-delegated-send={row.kind === "assistant" ? delegatedSendState(row.event) : undefined}>
            <div className={`${bubble} min-w-0 rounded-2xl rounded-tr-md px-3 py-2`}>
              <p className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs font-medium text-muted">
                {owner ? <><UserRound aria-hidden className="size-3.5" />{t("observe.senderOwner")}</>
                  : row.kind === "assistant" ? <><Bot aria-hidden className="size-3.5 text-violet" />{t("aiSender")}</> : t("observe.senderSelf")}
                {snapshot.contacts && <span>→ {peerName(row.event)}</span>}
                <Stamp event={row.event} />
              </p>
              <p className={`${plain} mt-0.5 text-sm text-txt`}>{row.event.text}</p>
              <div className="mt-1 flex flex-wrap items-center gap-1">
                {row.kind === "assistant" && (() => {
                  const state = delegatedSendState(row.event);
                  const failed = state === "failed" || state === "unknown";
                  return <span data-delegated-send-state={state}
                    className={`inline-flex items-center gap-1 text-xs ${state === "failed" ? "text-red" : state === "unknown" ? "text-yellow-500" : "text-muted"}`}>
                    <Send aria-hidden className="size-3" />{state === "verified" ? t("event.owner_verified_sent") : t(`observe.sendState.${state}`)}
                  </span>;
                })()}
                {row.kind === "assistant" && !owner && <button type="button" className={toggle} aria-expanded={open.has(row.event.seq)}
                  onClick={() => toggleSeq(row.event.seq)}>{t("observe.details")}</button>}
                <BubbleMenu snapshot={snapshot} seq={row.event.seq} onQuote={onQuote} onPin={onPin ? () => onPin(row.event.seq) : undefined}
                  pinLabel={t(pinned(row.event.seq) ? "feedback.pinned" : "feedback.pin")} pinDisabled={pending || pinned(row.event.seq)} />
              </div>
            </div>
            {row.kind === "assistant" && !owner && open.has(row.event.seq) &&
              <Process peerName={peerName} events={row.steps} byRef={byRef} showEmpty />}
          </li>;
          })()
          : row.kind === "handled" ? <li key={row.event.seq} data-delegated-row data-delegated-bubble="decision-handled"
            data-delegated-decision-id={row.event.decision_id ?? undefined}><DelegatedDecisionHandled choice={row.event.text} /></li>
          : row.kind === "notice" ? <li key={row.event.seq} data-delegated-row data-delegated-bubble="notice"
            className={`${wide} w-fit rounded-full border border-line px-3 py-1 text-xs text-muted`}>{t("event.owner_resume")}</li>
          : <li key={row.event.seq} data-delegated-row data-delegated-bubble="private"
            className="mx-auto flex w-fit max-w-[88%] items-start gap-1.5 rounded-full border border-line px-3 py-1 text-xs text-muted">
            <Lock aria-hidden className="mt-0.5 size-3 shrink-0" /><span><span className="font-medium">{t("observe.privateNote")}</span> · {row.event.text}</span>
          </li>,
        ])}
        {insertSlots(Number.MAX_SAFE_INTEGER)}
        {(candidate || active) && <li className="ml-auto w-full max-w-[94%] min-w-0"
          data-delegated-row data-delegated-bubble="candidate">
          {candidate ?? <div className={`${styles.bubbleAssistant} rounded-2xl rounded-tr-md px-3 py-2`}>
            <p className="flex items-center gap-1.5 text-xs text-muted" role="status">
              <span aria-hidden className={styles.statusDot} data-tone="busy" />{idle}</p>
          </div>}
          {/* The turn behind this draft (model reasoning, tools) stays behind "Details". */}
          <div className={candidate ? undefined : "flex justify-end"}>
            <button type="button" className={toggle} aria-expanded={open.has(pendingSeq)} data-delegated-details
              onClick={() => toggleSeq(pendingSeq)}>{t("observe.details")}</button>
          </div>
          {open.has(pendingSeq) && <Process peerName={peerName} events={current} byRef={byRef} showEmpty />}
        </li>}
        {idleRow}
      </ol> : <p className="text-xs text-muted">{t("noExternal")}</p>}
    </section>
    {!!rest.length && <details className={section} data-delegated-local>
      <summary className="cursor-pointer text-sm font-medium text-txt">{t("localExecution", { count: rest.length })}</summary>
      <ol className="mt-2 grid gap-2.5 text-xs">
        {rest.map((event) => <ProcessStep key={event.seq} event={event} byRef={byRef} peer={event.contact == null ? undefined : peerName?.(event)} />)}
      </ol>
    </details>}
  </>;
}
