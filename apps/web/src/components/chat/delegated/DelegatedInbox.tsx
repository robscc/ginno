"use client";

/**
 * Global delegated-chat inbox (feat/delegated-inbox): every mandate of the project in one list,
 * grouped as 需要我处理 / 正在进行 / 已完成 by the server's `bucket`.
 *
 * Ownership never moves: each row acts on its own `session_id` (the session the mandate was
 * created in), never on the session the user happens to have open. Observe windows open through
 * the existing detachDelegation() path with the mandate's own address.
 */

import { delegationPeer, displayPeer } from "./sessionState";
import { RecipientStatus } from "./RecipientStatus";
import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { ExternalLink, UserRound } from "lucide-react";
import {
  actDelegatedInboxRow, getDelegatedChat, type DelegatedDecisionChoice, type DelegatedInboxItem,
  type DelegatedPendingDecision, type DelegatedSnapshot,
} from "@/lib/api/delegatedChat";
import type { DelegatedAddress } from "@/lib/delegatedReferences";
import { DelegatedDecisionCard } from "./DelegatedDecisionCard";
import { detachDelegation } from "./delegatedWindows";
import { delegatedStatus } from "./Status";
import { actions, button, plain } from "./delegatedStyles";

export const INBOX_BUCKETS = ["action", "active", "done"] as const;
export type InboxBucket = (typeof INBOX_BUCKETS)[number];

/** Loosely typed translator: keys are built from server-given semantic ids (phase, reason). */
type Translate = (key: string, values?: Record<string, number>) => string;

/** Relative time from an ISO timestamp in the UI language. Coarse on purpose: minute → hour → day. */
export function relativeTime(iso: string | null | undefined, t: Translate) {
  if (!iso) return "";
  const then = Date.parse(iso);
  if (!Number.isFinite(then)) return "";
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - then / 1000));
  if (seconds < 60) return t("inbox.time.now");
  if (seconds < 3600) return t("inbox.time.minutes", { n: Math.floor(seconds / 60) });
  if (seconds < 86400) return t("inbox.time.hours", { n: Math.floor(seconds / 3600) });
  return t("inbox.time.days", { n: Math.floor(seconds / 86400) });
}

/** The one-line status: the same phase label the session panel and the observe window use. */
export function inboxStatus(item: DelegatedInboxItem, t: Translate) {
  return t(`phase.${item.phase}`);
}

const endedPhases: readonly string[] = ["taken", "unknown", "error"];

/** One inbox row: who, what for, where it stands, the latest line and why the owner is expected. */
export function InboxRow({ item, pending, decision, decisionError, onOpenSession, onObserve, onToggleDecision, onAct, onDecide }: {
  item: DelegatedInboxItem;
  pending: boolean;
  /** `undefined` = card closed, `null` = opened but the question is already gone, else the card. */
  decision: DelegatedPendingDecision | null | undefined;
  decisionError?: string;
  onOpenSession: () => void;
  onObserve: () => void;
  onToggleDecision: () => void;
  onAct: (command: "take_over" | "end") => void;
  onDecide: (choice: DelegatedDecisionChoice) => void;
}) {
  const t = useTranslations("delegatedChat");
  const [confirmEnd, setConfirmEnd] = useState(false);
  const status = inboxStatus(item, t as unknown as Translate);
  const ended = item.bucket === "done" || item.phase === "finished" || item.phase === "expired";
  const lastPeer = item.last_message?.contact == null ? undefined : item.contacts?.[item.last_message.contact];
  const text = t as unknown as Translate;
  const reasons = item.needs_action.map((key) => text(`inbox.reason.${key}`)).join(" · ");
  const canTakeOver = !ended && !endedPhases.includes(item.phase);
  // P2 ⑫ 跟进提醒：对方迟迟未回时服务端把 `followup` 放进 needs_action，整行给一层浅黄底提示「该跟进了」。
  const followup = item.needs_action.includes("followup");
  return <li className={`grid gap-2 border-b border-line px-3 py-3 last:border-b-0${followup ? " bg-yellow/5" : ""}`}
    data-delegated-inbox-row={item.id} data-delegated-bucket={item.bucket} data-delegated-session={item.session_id}
    data-delegated-inbox-followup={followup || undefined}>
      <div className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-2">
        <button type="button" onClick={onOpenSession} data-delegated-inbox-open title={t("inbox.openSession")}
          className="grid min-w-0 gap-0.5 rounded-md text-left hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
          <span className="flex min-w-0 items-baseline gap-2">
            <span className="truncate text-sm font-semibold text-txt" data-delegated-inbox-peer>{delegationPeer(item)}</span>
            <span className="shrink-0 truncate text-[11px] text-faint">{item.account_label}</span>
          </span>
          <span className={`${plain} line-clamp-1 text-xs text-txt`}>{item.goal}</span>
          <span className="grid min-w-0 gap-0.5 text-xs text-muted" data-delegated-inbox-reason={item.needs_action.join(",") || undefined}>
            <span className="flex min-w-0 flex-wrap items-center gap-x-1.5">
              <span data-delegated-inbox-status>{status}</span>
              {reasons && <span className="font-medium text-yellow-500" data-delegated-inbox-why>· {reasons}</span>}
            </span>
            {item.last_message && <span className={`${plain} min-w-0 truncate`}>
              <span className="text-faint">{lastPeer && `${displayPeer(item, lastPeer)} · `}{text(`inbox.author.${item.last_message.author}`)}{" · "}</span>{item.last_message.text}
            </span>}
          </span>
        </button>
        <span className="shrink-0 pt-0.5 text-[11px] tabular-nums text-faint" data-delegated-inbox-time>
          {relativeTime(item.last_message?.at ?? item.created_at, text)}</span>
      </div>
      <RecipientStatus contacts={item.contacts} />
      <div className={actions} data-delegated-inbox-actions>
        <button type="button" className={button} data-delegated-inbox-action="observe" onClick={onObserve}>
          <ExternalLink aria-hidden className="size-3.5" />{t("inbox.observe")}</button>
        {item.has_pending_decision && !ended && <button type="button" className={`${button} border-violet font-semibold text-violet`}
          data-delegated-inbox-action="decide" aria-expanded={decision !== undefined} onClick={onToggleDecision}>{t("inbox.decide")}</button>}
        {canTakeOver && <button type="button" className={button} data-delegated-inbox-action="take_over" disabled={pending} onClick={() => onAct("take_over")}>
          <UserRound aria-hidden className="size-3.5" />{t("inbox.takeOver")}</button>}
        {!ended && (confirmEnd
          ? <>
            <button type="button" className={`${button} text-red`} data-delegated-inbox-action="end" disabled={pending} onClick={() => onAct("end")}>
              {t("confirmEnd")}</button>
            <button type="button" className={button} onClick={() => setConfirmEnd(false)}>{t("inbox.cancel")}</button>
          </>
          : <button type="button" className={button} data-delegated-inbox-action="end-confirm" disabled={pending} onClick={() => setConfirmEnd(true)}>
            {t("end")}</button>)}
      </div>
      {decision === null && <p className="text-xs text-muted" role="status">{t("inbox.decisionGone")}</p>}
      {decision && <DelegatedDecisionCard decision={decision} pending={pending} error={decisionError} onChoose={onDecide} />}
    </li>;
}

export function DelegatedInboxView({ project, items, loaded, error, onChanged }: {
  project: string;
  items: DelegatedInboxItem[] | null;
  loaded: boolean;
  error: string | null;
  /** After an action from here the list refreshes; the owning session's panel hears the same event. */
  onChanged?: () => void;
}) {
  const t = useTranslations("delegatedChat");
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  // decision cards: `undefined` = wanted but not fetched yet, `null` = opened, question already gone.
  const [decisions, setDecisions] = useState<Record<string, DelegatedPendingDecision | null | undefined>>({});
  const rows = useMemo(() => items ?? [], [items]);
  useEffect(() => {
    // Rows that leave the list drop their open card.
    setDecisions((current) => {
      const alive = new Set(rows.map((item) => item.id));
      const next = Object.fromEntries(Object.entries(current).filter(([id]) => alive.has(id)));
      return Object.keys(next).length === Object.keys(current).length ? current : next;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items]);

  const groups = useMemo(() => INBOX_BUCKETS.map((bucket) => ({
    bucket, label: t(`inbox.group.${bucket}`), rows: rows.filter((item) => item.bucket === bucket),
  })), [rows, t]);

  async function run(item: DelegatedInboxItem, request: () => Promise<DelegatedSnapshot>) {
    setBusy(item.id); setFailure(null);
    try {
      await request();
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(null);
      onChanged?.();
    }
  }
  async function toggleDecision(item: DelegatedInboxItem) {
    if (item.id in decisions) {
      setDecisions((current) => {
        const next = { ...current };
        if (current[item.id] === undefined) { next[item.id] = null; return next; }
        delete next[item.id];
        return next;
      });
      return;
    }
    setDecisions((current) => ({ ...current, [item.id]: undefined }));
    try {
      const snapshot = await getDelegatedChat({ project_slug: project, session_id: item.session_id }, item.id);
      setDecisions((current) => (current[item.id] === undefined ? { ...current, [item.id]: snapshot.pending_decision } : current));
    } catch (error) {
      setDecisions((current) => ({ ...current, [item.id]: null }));
      setFailure(error instanceof Error ? error.message : String(error));
    }
  }
  function observe(item: DelegatedInboxItem) {
    const address: DelegatedAddress = { project_slug: project, session_id: item.session_id, mandate_id: item.id };
    void detachDelegation(address).then((ok) => { if (!ok) setFailure(t("inbox.observeFailed")); });
  }

  return <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col px-2 py-4 sm:px-4" data-delegated-inbox data-delegated-inbox-project={project}>
    <header className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 px-2">
      <h1 className="text-lg font-semibold text-txt">{t("inbox.title")}</h1>
      <span className="text-xs text-muted">{t("inbox.subtitle")}</span>
    </header>
    {failure && <p role="alert" className="mx-2 mt-2 rounded-md border border-red/40 bg-red/10 px-3 py-1.5 text-xs text-red">{failure}</p>}
    {error && <p role="alert" className="mx-2 mt-2 text-xs text-red">{t("inbox.loadFailed")}</p>}
    {!loaded && <p className="px-2 py-6 text-sm text-muted">{t("inbox.loading")}</p>}
    {loaded && rows.length === 0 && <section className="mt-6 rounded-lg border border-dashed border-line2 px-4 py-10 text-center"
      data-delegated-inbox-empty>
      <p className="text-sm font-medium text-txt">{t("inbox.empty")}</p>
      <p className="mt-1 text-xs text-muted">{t("inbox.emptyHint")}</p>
    </section>}
    {rows.length > 0 && groups.map((group) => <section key={group.bucket} className="mt-4 grid gap-1"
      data-delegated-inbox-group={group.bucket} aria-label={group.label}>
      <h2 className="flex items-center gap-2 px-2 text-xs font-medium text-muted">
        {group.label}<span className="rounded-full bg-card2 px-1.5 text-[11px] tabular-nums" data-delegated-inbox-count={group.bucket}>{group.rows.length}</span>
      </h2>
      <ul className="overflow-hidden rounded-lg border border-line bg-card">
        {group.rows.length === 0 && <li className="px-3 py-3 text-xs text-faint">{t("inbox.groupEmpty")}</li>}
        {group.rows.map((item) => <InboxRow key={item.id} item={item} pending={busy === item.id}
          decision={decisions[item.id]} decisionError={failure ?? undefined}
          onOpenSession={() => window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id: item.session_id } }))}
          onObserve={() => observe(item)} onToggleDecision={() => void toggleDecision(item)}
          onAct={(command) => void run(item, () => actDelegatedInboxRow(project, item, { action: command }, crypto.randomUUID()))}
          onDecide={(choice) => void run(item, () => actDelegatedInboxRow(project, item, { action: "owner_decide", ...choice }, crypto.randomUUID()))} />)}
      </ul>
    </section>)}
  </div>;
}
