"use client";

import { useId, useState } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import type { Submit } from "./DraftCard";
import { button, card, field, plain } from "./delegatedStyles";

export function EndControls({ enabled, pending, submit }: { enabled: boolean; pending: boolean; submit: Submit }) {
  const t = useTranslations("delegatedChat");
  const [open, setOpen] = useState(false);
  const [item, setItem] = useState("");
  const [due, setDue] = useState("");
  const [badInput, setBadInput] = useState(false);
  const errorId = useId();
  const title = item.trim();
  const invalid = badInput || (due && !(new Date(due).getTime() > Date.now()));
  const error = invalid ? "invalid" : due && !title ? "missing" : null;

  if (!open) return <button type="button" className={button} disabled={pending} onClick={() => setOpen(true)}>{t("end")}</button>;
  return <>
    {enabled && <fieldset disabled={pending} className="grid min-w-0 basis-full gap-2 text-muted">
      <label className="grid min-w-0 gap-1">{t("linkage.item")}
        <input className={`${field} max-sm:min-h-11`} value={item} maxLength={200} onChange={(e) => setItem(e.target.value)}
          aria-invalid={error === "missing"} aria-describedby={error === "missing" ? errorId : undefined} />
      </label>
      <label className="grid min-w-0 gap-1">{t("linkage.due")}
        <input type="datetime-local" className={`${field} max-sm:min-h-11`} value={due}
          aria-invalid={!!invalid} aria-describedby={invalid ? errorId : undefined}
          onChange={(e) => { setDue(e.target.value); setBadInput(!e.target.validity.valid); }} />
      </label>
      {error && <p id={errorId} role="alert" className="text-red">{t(`linkage.${error}`)}</p>}
      <p>{t("linkage.reminder")}</p>
    </fieldset>}
    <button type="button" className={`${button} text-red`} disabled={pending || !!error} onClick={() => {
      if (enabled && due && !(new Date(due).getTime() > Date.now())) { setBadInput(true); return; }
      void submit(enabled && title ? { action: "end", follow_ups: [{ title, ...(due ? { due } : {}) }] } : { action: "end" });
    }}>{t("confirmEnd")}</button>
    <button type="button" className={button} disabled={pending} onClick={() => {
      setOpen(false); setItem(""); setDue(""); setBadInput(false);
    }}>{t("cancelEdit")}</button>
  </>;
}

export function LinkageResult({ result }: { result: DelegatedSnapshot["close_linkage_result"] }) {
  const t = useTranslations("delegatedChat.linkage");
  const reason = result?.skipped_schedule;
  const confirmed = !!result && (!!result.schedule || reason != null);
  return <div role="status" className={`${card} ${plain} grid gap-1 text-sm text-txt`}>
    {confirmed ? <p>{result?.schedule ? t("scheduled", { at: result.schedule.at.replace("T", " ") })
      : t(reason === "no_due_time" ? "noDue" : reason === "due_in_past" ? "past" : reason === "error" ? "failed" : "unknownSchedule")}</p>
      : t("unknown")}
  </div>;
}
