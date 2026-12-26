"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { CheckCircle2 } from "lucide-react";
import type { DelegatedSnapshot, DelegatedOperation, DelegatedFeedbackCommand } from "@/lib/api/delegatedChat";
import { delegatedSource, openDelegatedLink } from "@/lib/delegatedReferences";
import { delegatedHandledDecisions } from "./observeModel";
import { DraftCard } from "./DraftCard";
import { delegatedFinalReport, exactDraftAction, pendingDeliveries, type DelegatedSessionState } from "./sessionState";
import { DelegatedPrepareCard } from "./DelegatedPrepareCard";

const button = "rounded-md border border-line2 px-2 py-1 text-xs text-txt hover:bg-hover disabled:opacity-50";
const primary = `${button} border-violet text-violet`;
const plain = "whitespace-pre-wrap break-words [overflow-wrap:anywhere]";

type Send = (command: DelegatedFeedbackCommand) => ReturnType<DelegatedSessionState["reportAction"]>;

function Evidence({ snapshot, refs }: { snapshot: DelegatedSnapshot; refs: string[] }) {
  const t = useTranslations("delegatedChat.feedback");
  const sources = [...new Set(refs)].filter((ref) => ref === "result" || /^\d{1,15}$/.test(ref))
    .map((ref) => delegatedSource(snapshot, ref === "result" ? ref : Number(ref))).filter((source) => source !== undefined);
  const receipts = [...new Set(refs)].filter((ref) => snapshot.feedback?.operations.some((op) => op.id === ref)
    || snapshot.feedback?.receipts?.some((receipt) => receipt.id === ref));
  return sources.length || receipts.length ? <span className="flex flex-wrap gap-x-2 gap-y-1">
    {sources.map((source, index) => <button type="button" key={source.source} className="text-xs text-violet hover:underline"
      onClick={() => openDelegatedLink(source)}>{t("source", { number: index + 1 })}</button>)}
    {receipts.map((ref, index) => <button type="button" key={ref} className="text-xs text-violet hover:underline" onClick={() => {
      const receipt = document.getElementById(`delegated-receipt-${snapshot.id}-${ref}`);
      const details = receipt?.closest("details");
      if (details) details.open = true;
      receipt?.focus({ preventScroll: true });
      receipt?.scrollIntoView({ block: "nearest" });
    }}>{t("operationSource", { number: index + 1 })}</button>)}
  </span> : null;
}

/** Questions the owner already settled, on either surface. Rendered from the mandate's
 *  `owner_decision` records so the card does not vanish the moment `pending_decision` clears. */
export function DelegatedHandledDecisions({ snapshot }: { snapshot: DelegatedSnapshot }) {
  const t = useTranslations("delegatedChat.feedback");
  const translate = t as (key: string) => string;
  const handled = delegatedHandledDecisions(snapshot);
  if (!handled.length) return null;
  return <ul className="grid gap-2" data-delegated-decisions-handled>
    {handled.map((item) => {
      const where = item.surface === "panel" || item.surface === "session" ? `decisionHandledIn.${item.surface}` : "decisionHandledElsewhere";
      return <li key={item.seq} data-delegated-decision-handled data-delegated-decision-id={item.decisionId ?? undefined}
        data-delegated-handled-surface={item.surface ?? undefined} className="grid gap-0.5 rounded-lg border border-line bg-card2 p-2">
        <p className="flex flex-wrap items-center gap-1.5 text-xs font-semibold text-txt">
          <CheckCircle2 aria-hidden className="size-3.5 text-green" /><span>{t("decisionHandled")}</span>
          <span className="font-normal text-muted">· {translate(where)}</span>
        </p>
        <p className={`${plain} text-sm text-txt`}>{item.choice.trim()
          ? item.choice : t("decisionOptionChosen", { option: item.optionId ?? "" })}</p>
      </li>;
    })}
  </ul>;
}

function Decision({ snapshot, disabled, send }: { snapshot: DelegatedSnapshot; disabled: boolean; send: Send }) {
  const t = useTranslations("delegatedChat.feedback");
  const question = snapshot.feedback?.question;
  const [answer, setAnswer] = useState("");
  if (!question) return null;
  return <form className="grid gap-2 rounded-lg border border-yellow/40 bg-card2 p-2" onSubmit={async (event) => {
    event.preventDefault();
    if (disabled || !answer.trim()) return;
    if (await send({ kind: "answer", ref: question.id, text: answer.trim() })) setAnswer("");
  }}>
    <h4 className="text-xs font-semibold text-txt">{t("decision")}</h4>
    <p className={`${plain} text-sm text-txt`}>{question.text}</p>
    <Evidence snapshot={snapshot} refs={question.refs} />
    <textarea aria-label={t("answer")} maxLength={600} rows={2}
      className="min-w-0 rounded-md border border-line2 bg-bg px-2 py-1 text-sm text-txt"
      value={answer} onChange={(event) => setAnswer(event.target.value)} />
    <div><button className={primary} disabled={disabled || !answer.trim()}>{t("sendDecision")}</button></div>
  </form>;
}

function Operation({ op, mandateId, disabled, send }: { op: DelegatedOperation; mandateId: string; disabled: boolean; send: Send }) {
  const t = useTranslations("delegatedChat.feedback");
  const approval = op.state === "awaiting_owner";
  const unknown = op.state === "unknown";
  return <li id={`delegated-receipt-${mandateId}-${op.id}`} tabIndex={-1} className="grid gap-1 rounded-md bg-card2 p-2">
    <p className="text-xs font-medium text-txt">{t(`actions.${op.action.kind}`)} · {t(`operation.${op.state}`)}</p>
    {op.before && <p className={`${plain} text-xs text-muted`}>{t("previous", { text: op.before })}</p>}
    {op.action.text && <p className={`${plain} text-sm text-txt`}>{op.action.text}</p>}
    <p className={`${plain} text-xs text-muted`}>{op.result || op.reason}</p>
    {(approval || unknown) && <div className="flex flex-wrap gap-2">
      <button type="button" className={primary} disabled={disabled}
        onClick={() => void send({ kind: unknown ? "verify_done" : "approve", ref: op.id })}>{t(unknown ? "verifiedDone" : "approve")}</button>
      <button type="button" className={button} disabled={disabled}
        onClick={() => void send({ kind: unknown ? "verify_not_done" : "reject", ref: op.id })}>{t(unknown ? "verifiedNotDone" : "reject")}</button>
    </div>}
  </li>;
}

export function DelegatedFeedbackCards({ snapshots, client, pending, error }: {
  snapshots: DelegatedSnapshot[]; client: DelegatedSessionState; pending: boolean; error?: boolean;
}) {
  const t = useTranslations("delegatedChat.feedback");
  const visible = snapshots.filter((snapshot) => {
    const report = snapshot.feedback;
    // A settled question keeps its card: the handled record is shown instead of the form.
    return delegatedHandledDecisions(snapshot).length > 0 || delegatedFinalReport(snapshot)
      || report && (report.question || report.highlights.length
      || report.failed || report.operations.some((op) => op.state === "awaiting_owner" || op.state === "unknown")
      || report.policy.report === "all" && (report.facts.length || report.operations.length || report.receipts?.length));
  });
  // 一句话交办的轻量确认卡：未启动且已有首句草稿的委托，在回报卡之前先给出确认入口。
  const prepared = snapshots.filter((snapshot) => !snapshot.started && snapshot.draft && !snapshot.draft.approved
    && (snapshot.phase === "ready" || snapshot.phase === "preparing"));
  const reviews = snapshots.filter(snapshot => snapshot.started && snapshot.phase === "review"
    && !pendingDeliveries(snapshot).length && exactDraftAction("approve", snapshot));
  return visible.length || prepared.length || reviews.length ? <div className="grid gap-3" aria-label={t("title")}>
    {prepared.map((snapshot) => <DelegatedPrepareCard key={`prepare-${snapshot.id}`} snapshot={snapshot} client={client} pending={pending}
      onOpen={({ id }) => openDelegatedLink({ project_slug: snapshot.project_slug, session_id: snapshot.session_id, mandate_id: id })} />)}
    {reviews.map(snapshot => <section key={`${snapshot.id}-${snapshot.draft!.id}-${snapshot.revision}`}
      className="grid gap-2 rounded-xl border border-violet/40 bg-card p-3" data-testid="delegated-review-card">
      <DraftCard snapshot={snapshot} pending={pending} submit={command => client.act(snapshot, command)} />
      <button type="button" className="justify-self-start text-xs text-violet hover:underline" onClick={() => openDelegatedLink({
        project_slug: snapshot.project_slug, session_id: snapshot.session_id, mandate_id: snapshot.id,
      })}>{t("openConversation")}</button>
    </section>)}
    {error && (reviews.length > 0 || prepared.length > 0) && <p role="alert" className="text-xs text-red">{t("actionFailed")}</p>}
    {visible.map((snapshot) => {
      const report = snapshot.feedback;
      const final = delegatedFinalReport(snapshot);
      const send: Send = (command) => client.reportAction(snapshot, command);
      const facts = report && (report.policy.report === "all" || final) ? report.facts : [];
      const needsDecision = report?.operations.filter((op) => op.state === "awaiting_owner" || op.state === "unknown") ?? [];
      const history = report?.operations.filter((op) => !needsDecision.includes(op)) ?? [];
      return <section key={snapshot.id} id={`delegated-feedback-${snapshot.id}`} tabIndex={-1}
        className="grid gap-2 rounded-xl border border-line bg-card p-3"
        aria-label={t("reportFor", { peer: snapshot.peer_label })}>
        <div className="flex flex-wrap items-center justify-between gap-1">
          <h3 className="text-sm font-semibold text-txt">{t("reportFor", { peer: snapshot.peer_label })}</h3>
          <button type="button" className="text-xs text-violet hover:underline" onClick={() => openDelegatedLink({
            project_slug: snapshot.project_slug, session_id: snapshot.session_id, mandate_id: snapshot.id,
          })}>{t("openConversation")}</button>
        </div>
        {final && <div className="grid gap-1 border-b border-line pb-2">
          <h4 className="text-xs font-semibold text-txt">{report?.outcome ? t(`outcome.${report.outcome}`) : t("final")}</h4>
          <p className={`${plain} text-sm text-txt`}>{final.text}</p>
          <Evidence snapshot={snapshot} refs={final.refs} />
        </div>}
        {facts.length > 0 && <ul className="grid gap-2">
          {facts.map((fact) => <li key={fact.key} className="grid gap-0.5">
            <p className={`${plain} text-sm text-txt`}><span className="mr-1.5 text-xs text-violet">{t(`fact.${fact.status}`)}</span>{fact.text}</p>
            {(fact.responsible || fact.next_step) && <p className={`${plain} text-xs text-muted`}>
              {[fact.responsible, fact.next_step].filter(Boolean).join(" · ")}</p>}
            <Evidence snapshot={snapshot} refs={fact.refs} />
          </li>)}
        </ul>}
        {report?.question && <Decision key={report.question.id} snapshot={snapshot} disabled={pending} send={send} />}
        <DelegatedHandledDecisions snapshot={snapshot} />
        {needsDecision.length > 0 && <ul className="grid gap-2">
          {needsDecision.map((op) => <Operation key={op.id} op={op} mandateId={snapshot.id} disabled={pending} send={send} />)}
        </ul>}
        {report?.highlights.map((item) => <blockquote key={item.id} className="grid gap-1 border-l-2 border-violet/40 pl-2">
          <p className="text-xs font-medium text-muted">{t("highlight")}</p>
          <p className={`${plain} text-sm text-txt`}>{item.text}</p>
          <Evidence snapshot={snapshot} refs={item.refs} />
        </blockquote>)}
        {report && (report.latest || history.length > 0 || report.receipts?.length || report.pending) && <details className="text-xs text-muted">
          <summary className="cursor-pointer">{t("assessment")}</summary>
          {report.pending && <p className="py-1" role="status">{t("working")}</p>}
          {report.latest && <div className="grid gap-1 py-1"><p className={plain}>{report.latest.text}</p>
            <Evidence snapshot={snapshot} refs={report.latest.refs} /></div>}
          {(history.length > 0 || !!report.receipts?.length) && <ul className="grid gap-2 py-1">
            {history.map((op) => <Operation key={op.id} op={op} mandateId={snapshot.id} disabled={pending} send={send} />)}
            {report.receipts?.map((receipt) => <li key={receipt.id} tabIndex={-1}
              id={`delegated-receipt-${snapshot.id}-${receipt.id}`} className={`${plain} rounded-md bg-card2 p-2`}>{receipt.text}</li>)}
          </ul>}
        </details>}
        {report?.failed && <div className="flex flex-wrap items-center gap-2 text-xs text-muted" role="status">
          {t("assessmentFailed")}<button type="button" className={button} disabled={pending}
            onClick={() => void send({ kind: "retry" })}>{t("retry")}</button>
        </div>}
        {report && error && <p role="alert" className="text-xs text-red">{t("actionFailed")}</p>}
      </section>;
    })}
  </div> : null;
}
