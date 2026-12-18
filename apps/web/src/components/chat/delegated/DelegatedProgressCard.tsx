"use client";

// 原会话里的「代聊进度卡」。
//
// 数据来源与回报卡相同：后端推 `delegated_chat.updated`（handlers/16-delegated-chat.ts →
// useDelegatedChat 刷新 mandates），本卡直接吃 DelegatedSnapshot 并随 revision 原地更新，
// 不往对话流追加任何消息。步骤与「最近一句」来自快照的只读字段 `progress`
// （后端 feat/delegated-inbox-api：steps=[{key,state}]，key 是语义键，文案全在前端 i18n；
// latest_reply 是最后一条己方发出的消息）；字段缺失时不显示步骤区，不伪造进度。
//
// 安静更新是硬约束：卡片内容区不带 aria-live / role=status，只有三种情况出现醒目横幅
// （需要我做决定 = pending_decision 非空 / 出现异常 = phase∈{unknown,error,expired} 或发送待核实 /
// 已结案 = phase∈{finished,closing}），判定在 delegatedProgressRules.ts 里纯函数化并单测。
// 三个操作复用现有动作：「旁听」= openDelegatedLink，「补充要求」= 现有私下指导
// `guide` 动作（client.act → updateDelegatedChat），「接管」= 现有 `take_over`。

import { RecipientStatus } from "./RecipientStatus";
import { useId, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import { Check, Circle, CircleAlert, Lock } from "lucide-react";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { openDelegatedLink } from "@/lib/delegatedReferences";
import { displayPeer, delegationPeer, canGuideFromSession, type DelegatedSessionState } from "./sessionState";
import {
  delegatedCardAlert, delegatedCardAlertKey, delegatedCardLatestReply, delegatedCardSteps, delegatedCardTakeover,
  delegatedCardVisible, type DelegatedCardAlert,
} from "./delegatedProgressRules";
import { actions, button, card, field, plain, primary } from "./delegatedStyles";

const ALERT_TONE: Record<DelegatedCardAlert, string> = {
  decision: "border-yellow/50 bg-yellow/10 text-txt",
  error: "border-red/50 bg-red/10 text-red",
  closed: "border-green/50 bg-green/10 text-txt",
};
const CARD_TONE: Record<DelegatedCardAlert, string> = {
  decision: "border-yellow/60", error: "border-red/50", closed: "border-green/50",
};
const STEP_TONE = {
  done: "text-green", todo: "text-muted", blocked: "text-red",
};

export function DelegatedProgressCard({ snapshot, client, pending }: {
  snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const translate = t as (key: string) => string;
  const has = t.has as (key: string) => boolean;
  const steps = delegatedCardSteps(snapshot);
  const latest = delegatedCardLatestReply(snapshot);
  const alert = delegatedCardAlert(snapshot);
  const alertKey = delegatedCardAlertKey(snapshot);
  const takeover = delegatedCardTakeover(snapshot);
  const canGuide = canGuideFromSession(snapshot);
  const [noting, setNoting] = useState(false);
  const [text, setText] = useState("");
  const [failed, setFailed] = useState(false);
  const [sent, setSent] = useState(false);
  const noteId = useId();
  const peer = delegationPeer(snapshot);
  const lastContact = snapshot.contacts && [...snapshot.events].reverse().find((event) => event.kind === "outgoing")?.contact;
  const lastPeer = lastContact == null ? undefined : snapshot.contacts?.[lastContact];

  async function guide(event: FormEvent) {
    event.preventDefault();
    const body = text.trim();
    if (!body || pending) return;
    setFailed(false);
    // Same private guidance the observe window sends: only Ginno sees it, the delegation keeps running.
    const result = await client.act(snapshot, { action: "guide", text: body });
    if (!result) { setFailed(true); return; }
    setText(""); setNoting(false); setSent(true);
  }

  return <section id={`delegated-progress-${snapshot.id}`} tabIndex={-1} data-testid="delegated-progress-card"
    data-delegated-card={snapshot.id} data-delegated-card-revision={snapshot.revision} data-delegated-card-phase={snapshot.phase}
    data-delegated-card-alert={alert ?? undefined}
    className={`${card} grid gap-2 rounded-xl border ${alert ? CARD_TONE[alert] : "border-line"}`}
    aria-label={t("card.title", { peer })}>
    {alert && alertKey && <p role="alert" data-delegated-card-alert-banner
      className={`flex items-start gap-1.5 rounded-md border px-2 py-1.5 text-xs font-semibold ${ALERT_TONE[alert]}`}>
      <CircleAlert aria-hidden className="mt-px size-3.5 shrink-0" />
      <span className="min-w-0">{has(`card.alert.${alertKey}`) ? translate(`card.alert.${alertKey}`) : t(`card.alert.${alert}`)}</span>
    </p>}
    <p className={`${plain} text-sm text-txt`}>
      <span className="font-semibold">{peer}</span>
      <span className="text-muted"> · {snapshot.goal}</span>
    </p>
    <RecipientStatus contacts={snapshot.contacts} />
    {steps && <ol className="grid gap-1" aria-label={t("card.stepsLabel")} data-delegated-card-steps>
      {steps.map((step) => <li key={step.key} data-delegated-card-step={step.state}
        className={`${plain} flex items-start gap-1.5 text-xs text-txt`}>
        {step.state === "done" ? <Check aria-hidden className={`mt-0.5 size-3.5 shrink-0 ${STEP_TONE.done}`} />
          : step.state === "blocked" ? <CircleAlert aria-hidden className={`mt-0.5 size-3.5 shrink-0 ${STEP_TONE.blocked}`} />
          : <Circle aria-hidden className={`mt-0.5 size-3.5 shrink-0 ${STEP_TONE.todo}`} />}
        <span>{has(`card.steps.${step.key}.${step.state}`) ? translate(`card.steps.${step.key}.${step.state}`) : t("card.stepOther")}</span>
        <span className="sr-only">{t(`card.state.${step.state}`)}</span>
      </li>)}
    </ol>}
    {latest && <p className={`${plain} text-xs text-muted`} data-delegated-card-latest>
      <span className="text-faint">{t("card.latest")}</span> {lastPeer && `${displayPeer(snapshot, lastPeer)} · `}{latest}
    </p>}
    <div className={`${actions} justify-end`} data-delegated-card-actions>
      <button type="button" className={button} data-delegated-card-action="observe" onClick={() => openDelegatedLink({
        project_slug: snapshot.project_slug, session_id: snapshot.session_id, mandate_id: snapshot.id,
      })}>{t("card.observe")}</button>
      <button type="button" className={button} data-delegated-card-action="guide" disabled={pending || !canGuide}
        aria-expanded={noting} aria-controls={noting ? noteId : undefined}
        onClick={() => { setNoting((open) => !open); setSent(false); setFailed(false); }}>{t("card.guide")}</button>
      {takeover && <button type="button" className={primary} data-delegated-card-action="takeover" disabled={pending}
        onClick={() => void client.act(snapshot, { action: takeover })}>
        {t(takeover === "take_over" ? "card.takeOver" : "card.resume")}</button>}
    </div>
    {noting && <form id={noteId} className="grid gap-1.5" data-delegated-card-guide onSubmit={(event) => void guide(event)}>
      <label className="grid gap-1 text-xs text-muted">
        <span className="inline-flex items-center gap-1"><Lock aria-hidden className="size-3" />{t("card.guideHint")}</span>
        <textarea className={`${field} bg-bg`} rows={2} maxLength={600} value={text} disabled={pending}
          placeholder={t("observe.guidePlaceholder")} onChange={(event) => setText(event.target.value)} />
      </label>
      <div className={actions}>
        <button type="submit" className={primary} disabled={pending || !text.trim()}>{t("card.sendGuide")}</button>
        <button type="button" className={button} onClick={() => { setNoting(false); setFailed(false); }}>{t("cancelEdit")}</button>
      </div>
      {failed && <p role="alert" className="text-xs text-red">{t("card.guideFailed")}</p>}
    </form>}
    {sent && !noting && <p className="text-xs text-muted" data-delegated-card-guide-sent>{t("card.guideSent")}</p>}
  </section>;
}

/** Every running delegation of this session, in the order the snapshot list gives. */
export function DelegatedProgressCards({ snapshots, client, pending }: {
  snapshots: DelegatedSnapshot[]; client: DelegatedSessionState; pending: boolean;
}) {
  const visible = snapshots.filter(delegatedCardVisible);
  if (!visible.length) return null;
  return <div className="grid gap-3" data-delegated-progress-cards>
    {visible.map((snapshot) => <DelegatedProgressCard key={snapshot.id} snapshot={snapshot} client={client} pending={pending} />)}
  </div>;
}
