"use client";

import { useState, useSyncExternalStore, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { Lock, Pause, Send, UserRound } from "lucide-react";
import {
  delegatedSendRefusal, sendDelegatedOwnerMessage, submitDelegatedDecision,
  type DelegatedDecisionChoice, type DelegatedOwnerSend, type DelegatedSnapshot,
} from "@/lib/api/delegatedChat";
import { delegatedSource, type DelegatedAddress } from "@/lib/delegatedReferences";
import { delegatedFinalReport, displayPeer, guidanceRecipient, type DelegatedSessionState } from "./sessionState";
import { delegatedDecisionView } from "./observeModel";
import { ownerSendRequestId } from "./ownerSendRequest";
import {
  clearSubmittedDraft, composerDraftKey, emptyComposerDraft, readComposerDraft, subscribeComposerDrafts, writeComposerDraft,
} from "./composerDraft";
import { useFollowScroll } from "./followScroll";
import { Status } from "./Status";
import { DelegatedTimeline } from "./DelegatedTimeline";
import { DraftCard, type Submit } from "./DraftCard";
import { FollowupControls } from "./FollowupControls";
import { DelegatedProgress } from "./DelegatedProgress";
import { DelegatedDecisionCard } from "./DelegatedDecisionCard";
import { DelegatedBubbleMenu, DelegatedBubbleMenuItem } from "./DelegatedBubbleMenu";
import { actions, button, card, plain, primary, toneButton } from "./delegatedStyles";
import styles from "./delegated.module.css";

const AT_END = Number.MAX_SAFE_INTEGER - 1;
const composerBox = "grid gap-1.5 border-t border-line p-2.5";

/** Fixed top bar of the observe window: who, how they are reached, status, sending mode, takeover. */
function ObserveBar({ snapshot, pending, submit, modeField }: {
  snapshot: DelegatedSnapshot; pending: boolean; submit: Submit; modeField: ReactNode;
}) {
  const t = useTranslations("delegatedChat");
  const { phase } = snapshot;
  const ended = phase === "expired" || phase === "finished";
  const taken = phase === "taken";
  return <div className="grid gap-2 border-b border-line px-3 py-2" data-delegated-bar>
    <div className="flex flex-wrap items-center gap-2">
      <Status snapshot={snapshot} dot className="font-medium text-txt" />
      <span className="min-w-0 flex-1" />
      {modeField}
      {!ended && (taken || phase === "error" || phase === "unknown"
        ? <button type="button" className={button} data-delegated-takeover="resume" disabled={pending}
          onClick={() => void submit({ action: "resume" })}>{t(phase === "unknown" ? "checkAndResume" : "resume")}</button>
        : <button type="button" className={`${button} inline-flex items-center gap-1`} data-delegated-takeover="take"
          disabled={pending} onClick={() => void submit({ action: "take_over" })}>
          <UserRound aria-hidden className="size-3.5" />{t("observe.takeOverMine")}</button>)}
    </div>
    {taken && <p role="status" className={`${styles.pausedBanner} flex items-center gap-1.5 rounded px-2 py-1 text-xs font-medium text-txt`}>
      <Pause aria-hidden className="size-3.5 shrink-0" />{t("observe.pausedBanner")}
    </p>}
  </div>;
}

/** Bottom composer. Two states that never look alike: a private note to Ginno
 *  (cool, outlined, lock) versus a real message to the contact (warm, filled, send). */
function Composer({ snapshot, client, pending, canGuide }: {
  snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean; canGuide: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const [busy, setBusy] = useState<"owner_send" | "owner_interject" | null>(null);
  const [error, setError] = useState("");
  const [sent, setSent] = useState("");
  const taken = snapshot.phase === "taken";
  const recipient = taken ? snapshot : guidanceRecipient(snapshot);
  const key = composerDraftKey({ ...snapshot, binding_ref: recipient?.binding_ref ?? "" }, taken ? "direct" : "guide");
  // Select synchronously, including when another window takes over. Never carry input or IME
  // state across the private/direct boundary, even for the first render after a change.
  const draft = useSyncExternalStore(subscribeComposerDrafts, () => readComposerDraft(key), emptyComposerDraft);
  const { text } = draft;
  const tone = taken ? styles.direct : styles.guide;
  const peer = recipient ? displayPeer(snapshot, recipient) : t("unknownRecipient");
  const ready = snapshot.can_owner_send !== false;
  const locked = pending || busy !== null || !ready;

  async function guide() {
    const body = text.trim();
    if (taken || !canGuide || !recipient || !body || pending || busy || readComposerDraft(key) !== draft) return;
    // The note itself shows up in the chat flow as a private row, so no extra receipt is needed here.
    if (await client.act(snapshot, { action: "guide", text: body,
      ...(snapshot.contacts ? { recipient_ref: recipient.binding_ref } : {}) })) clearSubmittedDraft(key, draft);
  }
  /** owner_send keeps the takeover; owner_interject hands the chat back to Ginno after delivery. */
  async function sendAsMe(command: DelegatedOwnerSend["action"]) {
    const body = text.trim();
    const current = client.get().mandates.find((item) => item.id === snapshot.id);
    if (!taken || !body || locked || current?.phase !== "taken" || current.can_owner_send === false
      || composerDraftKey(current, "direct") !== key || readComposerDraft(key) !== draft) return;
    setBusy(command); setError(""); setSent("");
    // Same words retried -> same request id, so the server's idempotency check stops a double send.
    const request_id = ownerSendRequestId(command, body, draft.attempt ?? null);
    const submitted = { text, attempt: { command, text: body, id: request_id } };
    writeComposerDraft(key, submitted);
    try {
      await sendDelegatedOwnerMessage(client.host, snapshot, { action: command, text: body }, request_id);
      clearSubmittedDraft(key, submitted); setSent(body);
      await client.refresh(undefined, snapshot.id);
    } catch (failure) {
      const detail = failure instanceof Error && failure.message ? failure.message : String(failure);
      setError(delegatedSendRefusal(failure) === "CHANNEL_NOT_READY" ? t("observe.directWaiting")
        : t("observe.directFailed", { peer, detail }));
      await client.refresh(undefined, snapshot.id);
    } finally { setBusy(null); }
  }
  if (snapshot.phase === "expired" || snapshot.phase === "finished") return null;
  const label = taken ? t("observe.directPlaceholder", { peer }) : t("observe.guidePlaceholder");
  return <form key={key} className={`${composerBox} ${tone}`} data-delegated-composer={taken ? "direct" : "guide"}
    data-delegated-can-send={taken ? String(ready) : undefined}
    onSubmit={(event) => { event.preventDefault(); void (taken ? sendAsMe("owner_send") : guide()); }}>
      <p className="flex items-center gap-1.5 text-xs font-semibold">
        {taken ? <Send aria-hidden className={`size-3.5 ${styles.toneIcon}`} /> : <Lock aria-hidden className={`size-3.5 ${styles.toneIcon}`} />}
        <span className={styles.toneText}>{taken ? t("observe.directLabel") : t("observe.guideLabel")}{!taken && snapshot.contacts && ` · ${peer}`}</span>
        <span className="min-w-0 font-normal text-muted">{taken ? t("observe.directHint", { peer }) : t("observe.guideHint")}</span>
      </p>
      <div className="flex items-end gap-2">
        <textarea className="min-h-10 min-w-0 flex-1 rounded-md border border-line2 bg-bg px-2.5 py-1.5 text-sm text-txt focus:border-violet focus:outline-none"
          aria-label={label} placeholder={label} rows={1} value={text} disabled={!taken && (pending || !canGuide)}
          onChange={(event) => writeComposerDraft(key, { text: event.target.value })} />
        {taken ? <>
          <button type="button" className={`${toneButton} shrink-0 border border-line2 text-txt`} disabled={locked || !text.trim()}
            aria-label={t("observe.directInterjectButton", { peer })} title={t("observe.directInterjectHint")}
            data-delegated-interject onClick={() => void sendAsMe("owner_interject")}>
            <Send aria-hidden className="size-3.5" /><span className="max-sm:hidden">{t("observe.directInterject")}</span></button>
          <button type="submit" className={`${styles.directSend} ${toneButton} shrink-0`} disabled={locked || !text.trim()}
            aria-label={t("observe.directButton", { peer })}>
            <Send aria-hidden className="size-3.5" /><span className="max-sm:hidden">{t("observe.directButton", { peer })}</span></button>
        </> : <button type="submit" className={`${toneButton} shrink-0`} style={{ color: "var(--dc-tone)", borderColor: "var(--dc-tone-line)" }}
          disabled={pending || busy !== null || !canGuide || !text.trim()}>
          <Lock aria-hidden className="size-3.5" />{t(snapshot.pending_decision ? "answerPrivately" : "sendGuide")}</button>}
      </div>
      {taken && !ready && <p role="status" className={`${styles.toneText} flex items-center gap-1 text-xs`}>
        <Send aria-hidden className="size-3" />{t("observe.directWaiting")}</p>}
      {taken && error && <p role="alert" className={`${plain} text-xs text-red`}>{error}</p>}
      {taken && sent && !error && <p role="status" className={`${plain} text-xs text-muted`}>{t("observe.directSent", { peer })} · {sent}</p>}
    </form>;
}

export function MandateView({ snapshot, client, pending, invalidated, onQuote, onReview, settings, modeField }: {
  snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean; invalidated: boolean;
  onQuote: (address: DelegatedAddress) => void; onReview?: () => void; settings: ReactNode; modeField: ReactNode;
}) {
  const t = useTranslations("delegatedChat");
  const [confirmEnd, setConfirmEnd] = useState(false);
  const [decisionError, setDecisionError] = useState("");
  const [deciding, setDeciding] = useState(false);
  const { phase, pending_delivery: delivery } = snapshot;
  const ended = phase === "expired" || phase === "finished";
  const canGuide = !ended && phase !== "unknown" && (!snapshot.contacts || Boolean(
    guidanceRecipient(snapshot) && (snapshot.draft || snapshot.pending_decision)));
  const draft = snapshot.draft;
  const submit: Submit = (command) => client.act(snapshot, command);
  // The one pending question (from either surface). Answered ones are rendered from
  // the `owner_decision` events in the timeline, so they survive a reload.
  const decision = delegatedDecisionView(snapshot);
  const lastSeq = snapshot.events[snapshot.events.length - 1]?.seq ?? 0;
  const candidate = delivery ? <section className={`${styles.verify} grid gap-2 rounded-lg p-3`} aria-label={t("verifyDelivery")}>
    <h3 className="text-sm font-medium text-txt">{t("verifyDelivery")}</h3>
    <p className="text-xs text-muted">{t("verifyDeliveryHelp")}</p>
    <p className={`${plain} text-sm text-txt`}>{delivery.text}</p>
    <div className={actions}>
      <button type="button" className={button} disabled={pending}
        onClick={() => void submit({ action: "verify_delivery", send_key: delivery.send_key, verification: "sent" })}>{t("verifiedSent")}</button>
      <button type="button" className={button} disabled={pending}
        onClick={() => void submit({ action: "verify_delivery", send_key: delivery.send_key, verification: "not_sent" })}>{t("verifiedNotSent")}</button>
    </div>
  </section> : draft && !ended ? <div className={`${card} grid gap-2 border-violet/40`} data-delegated-draft>
    <DraftCard key={JSON.stringify([draft.id, snapshot.revision, draft.text])} snapshot={snapshot} submit={submit} pending={pending} />
  </div> : undefined;
  const follow = useFollowScroll(lastSeq * 2 + (candidate ? 1 : 0));
  const date = snapshot.expires_at ? new Date(snapshot.expires_at) : null;
  const report = delegatedFinalReport(snapshot);

  async function choose(choice: DelegatedDecisionChoice) {
    if (deciding || !decision) return;
    setDeciding(true); setDecisionError("");
    try {
      await submitDelegatedDecision(client.host, snapshot, choice, crypto.randomUUID());
      await client.refresh(undefined, snapshot.id);
    } catch {
      setDecisionError(t("observe.decision.failed"));
      await client.refresh(undefined, snapshot.id);
    } finally { setDeciding(false); }
  }
  const slots = decision ? [{ seq: AT_END, node: <DelegatedDecisionCard decision={decision} pending={deciding} error={decisionError}
    onChoose={(choice) => void choose(choice)} onBackToSession={onReview} /> }] : [];
  return <div className="flex min-h-0 flex-1 flex-col">
    <ObserveBar snapshot={snapshot} pending={pending} submit={submit} modeField={ended ? undefined :
      snapshot.mode === "full_auto" ? <span className="text-xs text-txt">{t("fullAuto")}</span>
      : modeField} />
    <DelegatedProgress snapshot={snapshot} />
    <div className="relative min-h-0 flex-1">
      <div ref={follow.scroll} onScroll={follow.onScroll} role="log" aria-label={t("observe.chatLog")}
        className={`${styles.scroll} h-full overflow-y-auto p-3`}>
        <div className="grid gap-3">
          <details className={`${card} text-xs`} data-delegated-settings>
            <summary className="cursor-pointer rounded font-medium text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
              {t("observe.settings")}</summary>
            <div className="mt-2 grid gap-2">
              <p className={`${plain} text-sm font-medium text-txt`}>{snapshot.goal}</p>
              <p className={`${plain} text-muted`}>{snapshot.scope}</p>
              {!!snapshot.resources?.length && <div className="text-muted">
                <p>{t("resources")}</p><ul className="mt-1 grid gap-0.5">{snapshot.resources.map((resource) => <li key={resource} className={plain}>{resource}</li>)}</ul>
              </div>}
              {date && !Number.isNaN(date.getTime()) && <p className="text-muted">{t("deadline")} · {date.toLocaleString()}</p>}
              <p className="text-muted">{snapshot.account_label} · {snapshot.instance_id}</p>
              <FollowupControls snapshot={snapshot} client={client} pending={pending} />
              {settings}
              {!ended && <div className={actions}>
                {snapshot.mode === "full_auto" && <button type="button" className={button} disabled={pending || phase === "unknown"}
                  onClick={() => void submit({ action: "set_mode", mode: "review" })}>{t("useReview")}</button>}
                {confirmEnd ? <>
                  <button type="button" className={`${button} text-red`} disabled={pending} onClick={() => void submit({ action: "end" })}>
                    {t("confirmEnd")}
                  </button>
                  <button type="button" className={button} onClick={() => setConfirmEnd(false)}>{t("cancelEdit")}</button>
                </> : <button type="button" className={button} disabled={pending} onClick={() => setConfirmEnd(true)}>{t("end")}</button>}
              </div>}
            </div>
          </details>
          {invalidated && !ended && <p role="status" className="text-xs text-muted">{t("previousDraftInvalidated")}</p>}
          {snapshot.mode === "full_auto" && !snapshot.started && !ended && <section className="grid gap-2 rounded-md border border-violet/40 p-2" aria-label={t("automaticAuthorization")}>
            <h3 className="text-sm font-medium text-txt">{t("automaticAuthorization")}</h3>
            <p className="text-xs text-muted">{t("automaticHelp")}</p>
            {snapshot.feedback?.policy.calendar_read && <p className="text-xs text-muted">{t("feedback.allowCalendar")}</p>}
            {snapshot.feedback?.policy.adjust_plan && <p className="text-xs text-muted">{t("feedback.allowPlan")}</p>}
            <div><button type="button" className={primary} disabled={pending || !snapshot.can_authorize_automatic || phase === "taken"}
              onClick={() => void submit({ action: "authorize_automatic" })}>{t("startAutomatic")}</button></div>
          </section>}
          {phase === "closing" && <p className="text-xs text-muted">{t("closingHelp")}</p>}
          {onReview && (report || snapshot.feedback && (snapshot.feedback.question || snapshot.feedback.failed
            || snapshot.feedback.operations.some((op) => op.state === "awaiting_owner" || op.state === "unknown"))) &&
            <div><button type="button" className={primary} onClick={onReview}>{t("feedback.backToReports")}</button></div>}
          <DelegatedTimeline snapshot={snapshot} onQuote={onQuote} slots={slots} candidate={candidate}
            idleText={!candidate && !decision && ["waiting", "settling", "closing"].includes(phase) ? t("observe.waitingPeer") : undefined}
            onPin={snapshot.feedback ? (seq) => void client.reportAction(snapshot, { kind: "pin", ref: String(seq) }) : undefined}
            pending={pending} />
          {snapshot.summary && <div className="grid gap-1 rounded bg-card2 p-2" data-delegated-source={ended ? "result" : undefined} tabIndex={ended ? -1 : undefined}>
            <p className={`${plain} text-sm text-txt`}>{snapshot.summary}</p>
            {ended && <div className="flex justify-end"><DelegatedBubbleMenu label={t("observe.messageMenu")}>
              <DelegatedBubbleMenuItem onClick={() => {
                const source = delegatedSource(snapshot, "result");
                if (source) onQuote(source);
              }}>{t("quoteResult")}</DelegatedBubbleMenuItem>
            </DelegatedBubbleMenu></div>}
          </div>}
          {!draft && phase === "error" && <div><button type="button" className={button} disabled={pending}
            onClick={() => void submit({ action: "regenerate" })}>{t("regenerate")}</button></div>}
        </div>
      </div>
      {follow.unread > 0 && <button type="button" onClick={follow.jumpToLatest}
        className={`${styles.unread} bottom-2 inline-flex items-center gap-1 rounded-full border border-line2 bg-card px-3 py-1.5 text-xs font-medium text-txt shadow hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet`}
        data-delegated-unread>{t("observe.newMessages")}</button>}
    </div>
    <Composer snapshot={snapshot} client={client} pending={pending} canGuide={canGuide} />
  </div>;
}
