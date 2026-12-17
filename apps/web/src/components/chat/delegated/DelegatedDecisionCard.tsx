"use client";

import { useId, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import { Check, CheckCircle2, CircleHelp } from "lucide-react";
import type { DelegatedDecisionChoice, DelegatedPendingDecision } from "@/lib/api/delegatedChat";
import { actions, button, plain } from "./delegatedStyles";
import styles from "./delegated.module.css";

/** The pending question as one card inside the chat flow. Plan / proposal /
 *  recommendation / options are rendered only when the snapshot carries them; an
 *  empty option list degrades to free text plus a way back to the owning session. */
export function DelegatedDecisionCard({ decision, pending, error, onChoose, onBackToSession }: {
  decision: DelegatedPendingDecision; pending: boolean; error?: string;
  onChoose: (choice: DelegatedDecisionChoice) => void; onBackToSession?: () => void;
}) {
  const t = useTranslations("delegatedChat");
  const [text, setText] = useState("");
  const input = useId();
  const rows = [
    ...(decision.plan ? [{ label: t("observe.decision.plan"), text: decision.plan }] : []),
    ...(decision.proposal ? [{ label: t("observe.decision.proposal"), text: decision.proposal }] : []),
    ...(decision.recommendation ? [{ label: t("observe.decision.advice"), text: decision.recommendation }] : []),
  ];
  const options = decision.options ?? [];
  function submit(event: FormEvent) {
    event.preventDefault();
    if (text.trim()) onChoose({ decision_id: decision.id, text: text.trim() });
  }
  return <section className={`${styles.decision} rounded-lg p-3`} aria-label={t("observe.decision.title")}
    data-delegated-decision={decision.id}>
    <h3 className="flex items-center gap-1.5 text-sm font-semibold text-txt">
      <CircleHelp aria-hidden className="size-4 text-yellow-500" />{t("observe.decision.title")}
    </h3>
    <p className={`${plain} mt-1.5 text-sm text-txt`}>{decision.question}</p>
    {!!decision.quotes?.length && <div className="mt-2">
      <p className="text-xs font-medium text-muted">{t("observe.decision.peerSays")}</p>
      {decision.quotes.map((quote, index) => <blockquote key={`${quote.event_id}-${index}`}
        className={`${plain} mt-1 border-l-2 border-line2 pl-2 text-xs text-muted`}>{quote.text}</blockquote>)}
    </div>}
    {!!rows.length && <dl className="mt-2 grid gap-1 text-xs">
      {rows.map((row) => <div key={row.label} className="grid gap-0.5">
        <dt className="font-medium text-muted">{row.label}</dt><dd className={`${plain} text-txt`}>{row.text}</dd>
      </div>)}
    </dl>}
    {!!options.length && <div className={`mt-2.5 grid gap-1.5 ${actions}`} role="group" aria-label={t("observe.decision.title")}>
      {options.map((option) => <button key={option.id} type="button" disabled={pending}
        className={`${button} grid justify-items-start gap-0.5 text-left ${styles.toneText}`} data-delegated-option={option.id}
        onClick={() => onChoose({ decision_id: decision.id, option_id: option.id })}>
        <span className="inline-flex items-center gap-1 font-semibold"><Check aria-hidden className="size-3.5" />{option.label}</span>
        {option.consequence && <span className={`${plain} font-normal text-muted`}>{t("observe.decision.consequence", { text: option.consequence })}</span>}
      </button>)}
    </div>}
    <form className="mt-2.5 grid gap-1.5" onSubmit={(event) => submit(event)}>
      <p className="text-xs text-muted">{options.length ? t("observe.decision.other") : t("observe.decision.freeHint")}</p>
      <div className={actions}>
        <textarea id={input} className="min-h-10 min-w-0 flex-1 basis-40 rounded-md border border-line2 bg-bg px-2.5 py-1.5 text-sm text-txt focus:border-violet focus:outline-none"
          aria-label={t("observe.decision.placeholder")} placeholder={t("observe.decision.placeholder")} rows={2} value={text}
          onChange={(event) => setText(event.target.value)} />
        <button type="submit" className={`${button} self-end border-violet font-semibold text-violet`} disabled={pending || !text.trim()}>
          {t("observe.decision.submit")}</button>
      </div>
      {!options.length && onBackToSession && <div>
        <button type="button" className={button} onClick={onBackToSession}>{t("observe.decision.backToSession")}</button>
      </div>}
    </form>
    {error && <p role="alert" className="text-xs text-red">{error}</p>}
  </section>;
}

/** Replaces the card in place after the owner's choice went through (from either surface). */
export function DelegatedDecisionHandled({ choice }: { choice: string }) {
  const t = useTranslations("delegatedChat");
  return <section className={`${styles.decisionHandled} rounded-lg px-3 py-2 text-xs text-muted`} data-delegated-decision-handled
    aria-label={t("observe.decision.handled", { choice })}>
    <p className="flex items-start gap-1.5"><CheckCircle2 aria-hidden className="mt-0.5 size-3.5 shrink-0 text-green" />
      <span>{t("observe.decision.handled", { choice })}</span></p>
  </section>;
}
