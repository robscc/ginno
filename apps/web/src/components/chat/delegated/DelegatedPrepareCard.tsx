"use client";

// 一句话交办的轻量确认卡。
//
// 数据来源：prepare_delegated_chat（owner_tool.py）在当前回合创建委托后，协调器会
// 发 `delegated_chat.updated`（handlers/16-delegated-chat.ts → useDelegatedChat 刷新
// mandates），所以卡片直接吃 DelegatedSnapshot（goal / scope / peer / draft），不另
// 造事件通道。只要委托「未启动且已有首句草稿」就渲染——无论来自一句话交办还是
// 面板创建。
//
// 默认只展示四项：和谁聊 / 聊什么 / 哪些事可以替我决定 / 第一条准备发什么（可就地
// 编辑）；口吻与发送方式是底部两个下拉；文件授权、回报策略等收进「更多设置」。
// 「确认发送并代聊」= 现有 `start` 动作；「修改」打开侧栏的委托面板。

import { useId, useState } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedMode, DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { displayPeer, draftRecipient, exactDraftAction, type DelegatedSessionState } from "./sessionState";
import { modeLabelKey } from "./createDraft";
import { ModeBoundary } from "./CreateForm";
import { styles } from "./formStyles";

type Open = (target: { id: string }) => void;

function Item({ label, children, className }: { label: string; children: React.ReactNode; className?: string }) {
  return <div className={`grid gap-0.5 ${className ?? ""}`}>
    <dt className="text-xs text-muted">{label}</dt>
    <dd className={`${styles.plain} text-sm text-txt`}>{children}</dd>
  </div>;
}

export function DelegatedPrepareCard({ snapshot, client, pending, onOpen }: {
  snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean; onOpen: Open;
}) {
  const t = useTranslations("delegatedChat");
  const draft = snapshot.draft!;
  const recipient = draftRecipient(snapshot);
  const peer = recipient ? (snapshot.contacts ? t("oneRecipient", { peer: displayPeer(snapshot, recipient) }) : recipient.peer_label)
    : t("unknownRecipient");
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(draft.text);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const boundaryId = useId();
  const start = exactDraftAction("start", snapshot);
  const parts = draft.parts ?? [draft.text];
  const fullAuto = snapshot.mode === "full_auto";
  const deadline = snapshot.expires_at ? new Date(snapshot.expires_at) : null;
  const canAuthorize = fullAuto && snapshot.can_authorize_automatic && snapshot.phase === "ready"
    && !snapshot.started && !snapshot.automatic_authorized && !snapshot.contacts && recipient
    && snapshot.feedback && snapshot.scope.trim() && deadline && deadline.getTime() > Date.now()
    && !snapshot.pending_delivery && snapshot.wait_reason !== "receipt" && draft.revision === snapshot.revision;
  const command = canAuthorize ? { action: "authorize_automatic" as const } : start;

  // 就地编辑首句：走现有 `edit` 动作保存到委托，再由用户点「确认发送」。
  async function save() {
    if (saving || pending || !text.trim()) return;
    setSaving(true);
    setFailed(false);
    try {
      const next = await client.act(snapshot, { action: "edit", ...(snapshot.contacts ? { recipient_ref: recipient?.binding_ref } : {}), draft_id: draft.id, text });
      if (!next) setFailed(true);
      else setEditing(false);
    } finally {
      setSaving(false);
    }
  }

  return <section id={`delegated-prepare-${snapshot.id}`} tabIndex={-1} data-testid="delegated-prepare-card"
    className="grid gap-2 rounded-xl border border-violet/40 bg-card p-3"
    aria-label={t("prepare.title", { peer })}>
    <header className="flex flex-wrap items-center justify-between gap-1">
      <h3 className="text-sm font-semibold text-txt">{t("prepare.title", { peer })}</h3>
      <button type="button" className="text-xs text-violet hover:underline" onClick={() => onOpen({ id: snapshot.id })}>
        {t("prepare.openPanel")}
      </button>
    </header>
    <dl className="grid gap-2">
      <Item label={t("prepare.who")}>{peer}<span className="text-xs text-muted"> · {recipient?.account_label ?? "—"}</span></Item>
      <Item label={t("prepare.goal")}>{snapshot.goal}</Item>
      <Item label={t("prepare.scope")}>{snapshot.scope || t("prepare.scopeEmpty")}</Item>
      <Item label={t("prepare.firstMessage")}>
        {editing ? <div className="grid gap-1">
          <textarea className={styles.field} rows={3} value={text} aria-label={t("editDraft")} autoFocus
            onChange={(event) => setText(event.target.value)} />
          <div className={styles.actions}>
            <button type="button" className={styles.primary} disabled={saving || pending || !text.trim() || text === draft.text}
              onClick={() => void save()}>{t("saveDraft")}</button>
            <button type="button" className={styles.button} disabled={saving} onClick={() => { setEditing(false); setText(draft.text); }}>
              {t("cancelEdit")}</button>
          </div>
          {failed && <p role="alert" className="text-xs text-red">{t("conflict")}</p>}
        </div> : parts.length > 1 ? <ol className="grid gap-1" aria-label={t("messagePreview")}>
          {parts.map((part, index) => <li key={index} className="rounded-md bg-card2 p-2">
            <span className="text-xs text-muted">{t("messagePart", { number: index + 1 })}</span>
            <p className={styles.plain}>{part}</p>
          </li>)}
        </ol> : <p className={styles.plain} data-testid="prepare-first-message">{draft.text}</p>}
      </Item>
    </dl>
    {fullAuto && <div className="grid gap-1 text-xs text-txt" data-testid="prepare-authorization">
      <strong>{t("automaticAuthorization")}</strong>
      <p>{t("deadline")} · {deadline?.toLocaleString() ?? "—"}</p>
      <p>{t("automaticHelp")}</p>
      {snapshot.feedback?.policy.calendar_read && <p>{t("feedback.allowCalendar")}</p>}
      {snapshot.feedback?.policy.adjust_plan && <p>{t("feedback.allowPlan")}</p>}
      {!!snapshot.resources?.length && <p className={styles.plain}>{t("resources")} · {snapshot.resources.join(", ")}</p>}
    </div>}
    {!fullAuto && parts.length === 1 && !editing && <div>
      <button type="button" className={styles.button} disabled={pending || !command} onClick={() => { setEditing(true); setText(draft.text); }}>
        {t("prepare.editFirst")}
      </button>
    </div>}
    <ModeBoundary id={boundaryId} mode={snapshot.mode} scope={snapshot.scope} />
    <div className="grid grid-cols-2 gap-2">
      <label className="grid gap-1 text-xs text-muted">
        <span>{t("mode")}</span>
        <select className={styles.field} value={snapshot.mode} disabled={pending || fullAuto || snapshot.phase !== "ready"}
          aria-describedby={boundaryId}
          onChange={(event) => void client.act(snapshot, { action: "set_mode", mode: event.target.value as DelegatedMode })}>
          <option value="review">{t(modeLabelKey.review)}</option>
          {!snapshot.requires_confirmation && <option value="auto">{t(modeLabelKey.auto)}</option>}
          {fullAuto && <option value="full_auto">{t(modeLabelKey.full_auto)}</option>}
        </select>
      </label>
      <label className="grid gap-1 text-xs text-muted">
        <span>{t("voice")}</span>
        <select className={styles.field} value={snapshot.profile?.name ?? ""} disabled={pending || !snapshot.profile}
          onChange={(event) => {
            const name = event.target.value;
            const preset = (["snippets", "direct", "warm", "formal"] as const).find((id) => t(`voicePresets.${id}.name`) === name);
            if (preset) void client.act(snapshot, { action: "set_profile", profile: {
              name, traits: t(`voicePresets.${preset}.traits`), samples: t(`voicePresets.${preset}.sample`),
            } });
          }}>
          <option value="">{t(snapshot.profile ? "customVoice" : "prepare.voiceFromSession")}</option>
          {(["snippets", "direct", "warm", "formal"] as const).map((id) =>
            <option key={id} value={t(`voicePresets.${id}.name`)}>{t(`voicePresets.${id}.name`)}</option>)}
        </select>
      </label>
    </div>
    <details className="text-xs text-muted">
      <summary className="cursor-pointer">{t("moreSettings")}</summary>
      <dl className="mt-2 grid gap-2">
        {!fullAuto && (snapshot.resources?.length ?? 0) > 0 && <Item label={t("resources")}>
          <ul>{(snapshot.resources ?? []).map((item) => <li key={item}>{item}</li>)}</ul>
        </Item>}
        {!fullAuto && snapshot.expires_at && <Item label={t("deadline")}>{new Date(snapshot.expires_at).toLocaleString()}</Item>}
        {snapshot.profile?.traits && <Item label={t("traits")}>{snapshot.profile.traits}</Item>}
        {snapshot.feedback && <Item label={t("feedback.policy")}>{t(`feedback.${snapshot.feedback.policy.report}`)}</Item>}
      </dl>
    </details>
    <div className={styles.actions}>
      <button type="button" className={styles.button} disabled={pending} onClick={() => onOpen({ id: snapshot.id })}>{t("prepare.modify")}</button>
      <button type="button" className={styles.primary} data-testid="prepare-start" disabled={pending || editing || !command}
        onClick={() => void client.act(snapshot, command!)}>{t(fullAuto ? "startAutomatic" : "prepare.confirm")}</button>
    </div>
  </section>;
}
