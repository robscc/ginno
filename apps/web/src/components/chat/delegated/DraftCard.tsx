"use client";

import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { displayPeer, draftRecipient, exactDraftAction, type DelegatedSessionState } from "./sessionState";
import { actions, button, field, messageCounts, plain, primary } from "./delegatedStyles";

export type Submit = (command: Parameters<DelegatedSessionState["act"]>[1]) => Promise<DelegatedSnapshot | undefined> | undefined;

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="grid gap-1 text-xs text-muted"><span>{label}</span>{children}</label>;
}

/** A draft waiting for the user's start/approval. Sits in the chat flow as a card. */
export function DraftCard({ snapshot, submit, pending }: { snapshot: DelegatedSnapshot; submit: Submit; pending: boolean }) {
  const t = useTranslations("delegatedChat");
  const draft = snapshot.draft!;
  const recipient = draftRecipient(snapshot);
  const peer = recipient ? (snapshot.contacts ? t("oneRecipient", { peer: displayPeer(snapshot, recipient) }) : recipient.peer_label)
    : t("unknownRecipient");
  const parts = draft.parts ?? [draft.text];
  const [messages, setMessages] = useState(parts);
  const [editing, setEditing] = useState(false);
  const command = exactDraftAction(snapshot.phase === "ready" ? "start" : "approve", snapshot);
  const editable = Boolean(command);
  const title = draft.approved ? "approvedDraft" : snapshot.phase === "ready" ? "firstDraft" :
    draft.reason === "finish" ? "closingDraft" : "draft";
  return <div className="grid gap-2">
    <h3 className="text-sm font-medium text-txt">{t(title)}</h3>
    <p className="text-xs text-muted">{t("to", { peer, account: recipient?.account_label ?? "—" })}</p>
    {parts.length === 1 ? <p className={`${plain} text-sm text-txt`}>{draft.text}</p> :
      <ol className="grid gap-1.5" aria-label={t("messagePreview")}>
        {parts.map((part, index) => <li key={index} className="grid gap-1 rounded-md bg-card2 p-2">
          <span className="text-xs text-muted">{t(index < (draft.sent_parts ?? 0) ? "messagePartSent" : "messagePart", { number: index + 1 })}</span>
          <p className={`${plain} text-sm text-txt`}>{part}</p>
        </li>)}
      </ol>}
    {draft.reason && !["reply", "finish"].includes(draft.reason) && <p className={`${plain} text-xs text-muted`}>{draft.reason}</p>}
    {editing && <div className="grid gap-2">
      {messages.map((message, index) => <div key={index} className="grid gap-1">
        <Field label={messages.length === 1 ? t("editDraft") : t("messagePart", { number: index + 1 })}>
          <textarea className={field} rows={messages.length === 1 ? 4 : 2} value={message}
            onChange={(event) => setMessages(messages.map((part, i) => index === i ? event.target.value : part))} />
        </Field>
        {messages.length > 1 && <div><button type="button" className={button} disabled={pending}
          aria-label={t("removeMessage", { number: index + 1 })}
          onClick={() => setMessages(messages.filter((_, i) => i !== index))}>{t("remove")}</button></div>}
      </div>)}
      {messages.length < messageCounts.length && <div><button type="button" className={button} disabled={pending}
        onClick={() => setMessages([...messages, ""])}>{t("addMessage")}</button></div>}
    </div>}
    {editable && <div className={actions}>
      {editing ? <>
        <button type="button" className={primary} disabled={pending || messages.some((part) => !part.trim())
          || (messages.length === parts.length && messages.every((part, index) => part === parts[index]))}
          onClick={() => void submit({ action: "edit", ...(snapshot.contacts ? { recipient_ref: recipient?.binding_ref } : {}), draft_id: draft.id, text: messages.join("\n\n"),
            ...(messages.length > 1 ? { parts: messages } : {}) })}>{t("saveDraft")}</button>
        <button type="button" className={button} onClick={() => { setEditing(false); setMessages(parts); }}>{t("cancelEdit")}</button>
      </> : <>
        {command && <button type="button" className={primary} disabled={pending} onClick={() => void submit(command)}>
          {parts.length > 1 ? t(command.action === "start" ? "startMessages" : "approveMessages", { count: parts.length }) :
            t(command.action === "start" ? "start" : "approve")}
        </button>}
        <button type="button" className={button} disabled={pending} onClick={() => setEditing(true)}>{t("editDraft")}</button>
        <button type="button" className={button} disabled={pending}
          onClick={() => void submit({ action: "regenerate", draft_id: draft.id })}>{t("regenerate")}</button>
      </>}
    </div>}
  </div>;
}
