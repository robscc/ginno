"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { canGuideFromSession, type DelegatedSessionState } from "./sessionState";

export type SessionGuidance = { messageId: string; text: string; suggested?: string };
const field = "w-full rounded-md border border-line2 bg-base px-2 py-1.5 text-sm text-txt";
const button = "rounded-md border border-line2 px-3 py-1.5 text-sm disabled:opacity-50";

export function DelegatedGuideDialog({ ownerTitle, selection, mandates, client, pending, close, onApplied }: {
  ownerTitle: string;
  selection: SessionGuidance;
  mandates: DelegatedSnapshot[];
  client: DelegatedSessionState;
  pending: boolean;
  close: () => void;
  onApplied: (id: string) => void;
}) {
  const t = useTranslations("delegatedChat");
  const dialog = useRef<HTMLDialogElement>(null);
  const [text, setText] = useState(selection.text);
  const choices = mandates.filter(canGuideFromSession);
  const [id, setId] = useState(() => selection.suggested && choices.some((item) => item.id === selection.suggested)
    ? selection.suggested : choices.length === 1 ? choices[0].id : "");
  const [failed, setFailed] = useState(false);
  const mandate = choices.find((item) => item.id === id);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    const el = dialog.current;
    el?.showModal();
    return () => { alive.current = false; el?.close(); };
  }, []);

  async function apply(event: FormEvent) {
    event.preventDefault();
    if (!mandate || !text.trim() || pending) return;
    setFailed(false);
    const result = await client.act(mandate, {
      action: "guide_from_session", text: text.trim(), source_message_id: selection.messageId,
    });
    if (!alive.current) return;
    if (result) onApplied(result.id);
    else setFailed(true);
  }

  return <dialog ref={dialog} aria-labelledby="delegated-guide-title"
    onCancel={(event) => { event.preventDefault(); if (!pending) close(); }}
    className="w-[min(92vw,30rem)] rounded-xl border border-line bg-panel p-4 text-txt shadow-xl backdrop:bg-black/40">
    <form className="grid gap-3" onSubmit={(event) => void apply(event)}>
      <div className="grid gap-1">
        <h2 id="delegated-guide-title" className="text-[1rem] font-semibold text-txt">{t("useInDelegation")}</h2>
        <p className="break-words text-xs text-muted">{t("ownerLabel", { title: ownerTitle })}</p>
      </div>
      <label className="grid gap-1 text-xs text-muted">{t("chooseMandate")}
        <select className={field} value={mandate?.id ?? ""} disabled={pending} onChange={(event) => setId(event.target.value)}>
          <option value="">{t("pickMandate")}</option>
          {choices.map((item) => <option value={item.id} key={item.id}>{item.peer_label} · {item.goal}</option>)}
        </select>
      </label>
      <label className="grid gap-1 text-xs text-muted">{t("privateGuide")}
        <textarea className={field} rows={4} value={text} disabled={pending} onChange={(event) => setText(event.target.value)} />
      </label>
      <p className="text-xs text-muted">{t("sessionGuideHint")}</p>
      {(!choices.length || failed) && <p role="alert" className="text-xs text-red">{t(choices.length ? "guideFailed" : "noGuideableMandate")}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className={button} disabled={pending} onClick={close}>{t("cancelEdit")}</button>
        <button type="submit" className={`${button} border-violet text-violet`} disabled={pending || !mandate || !text.trim()}>{t("applySessionGuide")}</button>
      </div>
    </form>
  </dialog>;
}
