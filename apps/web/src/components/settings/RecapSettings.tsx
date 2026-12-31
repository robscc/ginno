"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { getSettings, listModelConfigs, patchSettings } from "@/lib/runtime";

type Choice = { provider: string; model: string };
type Option = Choice & { label: string };
const key = (choice: Choice) => JSON.stringify([choice.provider, choice.model]);

export function RecapSettings() {
  const t = useTranslations("settings.recap");
  const common = useTranslations("settings.voice");
  const [options, setOptions] = useState<Option[]>();
  const [selected, setSelected] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<"idle" | "saving" | "saved" | "loadError" | "saveError">("idle");
  useEffect(() => {
    let active = true;
    setState("idle");
    Promise.all([getSettings(), listModelConfigs()]).then(([settings, result]) => {
      if (!active) return;
      if (settings.parseError || result.ok === false) throw new Error("Unavailable settings");
      const models = result.configs.filter(c => c.enabled && c.kind !== "asr").flatMap(c =>
        c.models.map(model => ({ provider: c.id, model, label: `${c.name || c.id} · ${model}` })));
      setOptions(models);
      setSelected(settings.recap_model == null ? "" : key(settings.recap_model as Choice));
    }).catch(() => { if (active) setState("loadError"); });
    return () => { active = false; };
  }, [attempt]);

  const choice = options?.find(option => key(option) === selected);
  const missing = !!selected && !choice;
  async function save() {
    if (missing || !options || state === "saving") return;
    setState("saving");
    try {
      await patchSettings({ recap_model: choice ? { provider: choice.provider, model: choice.model } : null });
      setState("saved");
    } catch { setState("saveError"); }
  }

  return <section className="min-w-0 space-y-4 p-6">
    <h2 className="text-lg font-semibold">{t("title")}</h2>
    {state === "loadError" ? <p role="alert" className="text-red">{t("loadError")} <button className="underline" onClick={() => setAttempt(n => n + 1)}>{common("retry")}</button></p>
      : !options ? <p role="status">{t("loading")}</p> : <>
        <label className="block max-w-xl space-y-1">
          <span>{t("model")}</span>
          <select className="field w-full min-w-0" value={selected} disabled={state === "saving"}
            onChange={e => { setSelected(e.target.value); setState("idle"); }}>
            <option value="">{t("follow")}</option>
            {missing && <option disabled value={selected}>{t("missing")}</option>}
            {options.map(option => <option key={key(option)} value={key(option)}>{option.label}</option>)}
          </select>
        </label>
        <div className="max-w-xl space-y-1 text-sm text-muted">
          <p>{t("scope")}</p>
          {choice && <p>{t("destination")}</p>}
          {missing && <p role="alert" className="text-red">{t("missing")}</p>}
          {!options.length && <p>{t("empty")}</p>}
          <Link className="text-violet underline" href="/settings/connections/model-api">{common("modelApi")}</Link>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className="rounded bg-violet px-3 py-1.5 text-white disabled:opacity-50"
            disabled={missing || state === "saving"} onClick={save}>{common("save")}</button>
          {state === "saved" && <span role="status">{common("saved")}</span>}
          {state === "saveError" && <span role="alert" className="text-red">{t("saveError")}</span>}
        </div>
      </>}
  </section>;
}
