"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import type { DelegatedSessionState } from "./sessionState";
import { actions, button, field, primary } from "./delegatedStyles";

const units = { days: 86400, hours: 3600, minutes: 60, seconds: 1 };
type Unit = keyof typeof units;
const choices = Object.keys(units) as Unit[];

export function reminderSeconds(amount: string, unit: Unit) {
  const seconds = Number(amount) * units[unit];
  return /^\d+$/.test(amount) && Number.isInteger(seconds) && seconds >= 60 && seconds <= 2592000 ? seconds : null;
}

type Props = { snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean };

export function FollowupControls(props: Props) {
  const { project_slug, session_id, id, phase, followup } = props.snapshot;
  if (phase === "finished" || phase === "expired") return null;
  // Reset edits on a different mandate or a remote configuration change, not on unrelated chat events.
  return <ReminderForm key={JSON.stringify([project_slug, session_id, id, followup?.remind_after, followup?.reminded_at])}
    {...props} />;
}

function ReminderForm({ snapshot, client, pending }: Props) {
  const t = useTranslations("delegatedChat.reminder");
  const { followup } = snapshot;
  const fired = Boolean(followup?.reminded_at || followup?.pending);
  const duration = followup?.remind_after ?? 86400;
  const currentUnit = choices.find((key) => duration % units[key] === 0) ?? "seconds";
  const currentAmount = duration / units[currentUnit];
  const [unit, setUnit] = useState(currentUnit);
  const [amount, setAmount] = useState(String(currentAmount));
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  // The session publishes an action error before awaiting a fresh snapshot.
  // Only the form which initiated the pending action should surface it here.
  const saveFailed = failed || (saving && pending && !!client.get().error);
  const seconds = reminderSeconds(amount, unit);
  const unchanged = !fired && seconds === followup?.remind_after;
  const interval = t(`interval.${currentUnit}`, { count: currentAmount });

  async function save(value: number | null) {
    if (pending || saving) return;
    setSaving(true);
    setFailed(false);
    // act serializes session actions, checks the current revision and refreshes after conflicts.
    const updated = await client.act(snapshot, { action: "set_followup", remind_after: value });
    setFailed(!updated);
    setSaving(false);
  }

  return <fieldset disabled={pending || saving} className="min-w-0 border-t border-line pt-2">
    <legend className="pr-2 font-medium text-txt">{t("title")}</legend>
    <div className="grid gap-2">
      <p role="status" className="text-txt">{saving && !saveFailed ? t("saving") : !followup ? t("off")
        : t(followup.pending ? "due" : fired ? "fired" : "armed", { interval })}</p>
      <p className="leading-relaxed text-muted">{t("hint")} {snapshot.contacts && t("shared")}</p>
      <div className="grid grid-cols-2 gap-2">
        <label className="grid gap-1">{t("amount")}
          <input className={`${field} max-sm:min-h-11`} inputMode="numeric" value={amount} aria-invalid={seconds === null}
            onChange={(event) => setAmount(event.target.value)} />
        </label>
        <label className="grid gap-1">{t("unit")}
          <select className={`${field} max-sm:min-h-11`} value={unit} onChange={(event) => setUnit(event.target.value as Unit)}>
            {choices.map((key) => <option key={key} value={key}>{t(`units.${key}`)}</option>)}
          </select>
        </label>
      </div>
      {seconds === null && <p role="alert" className="text-red">{t("invalid")}</p>}
      {saveFailed && <p role="alert" className="text-red">{t("failed")}</p>}
      <div className={actions}>
        <button type="button" className={primary} disabled={seconds === null || unchanged}
          onClick={() => seconds !== null && void save(seconds)}>{t(!followup ? "enable" : fired ? "again" : "adjust")}</button>
        {followup && <button type="button" className={button} onClick={() => void save(null)}>{t("cancel")}</button>}
      </div>
    </div>
  </fieldset>;
}
