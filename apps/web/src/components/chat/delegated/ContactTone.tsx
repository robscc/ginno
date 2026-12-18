import { useEffect, useId, useState } from "react";
import { useTranslations } from "next-intl";
import type { DelegatedBinding } from "@/lib/api/delegatedChat";
import { loadTone, saveTone, toneKey } from "@/lib/api/delegatedTone";
import { styles } from "./formStyles";

export function ContactTone({ binding }: { binding: DelegatedBinding }) {
  const t = useTranslations("delegatedChat");
  const contact = toneKey(binding);
  if (!contact) return <p role="status" className="text-xs text-muted">{t("toneUnavailable")}</p>;
  // A different binding gets a fresh editor, including when returning to a previous contact.
  return <ToneEditor key={contact} contact={contact} label={t("bindingOption", {
    peer: binding.peer_label, account: binding.account_label, instance: binding.instance_id,
  })} />;
}

function ToneEditor({ contact, label }: { contact: string; label: string }) {
  const t = useTranslations("delegatedChat");
  const id = useId();
  const [attempt, setAttempt] = useState(0);
  const [saved, setSaved] = useState("");
  const [text, setText] = useState("");
  const [status, setStatus] = useState<"loading" | "loadError" | "ready" | "saving" | "saveError" | "done">("loading");
  useEffect(() => {
    const controller = new AbortController();
    void loadTone(contact, controller.signal).then((value) => {
      if (controller.signal.aborted) return;
      setSaved(value);
      setText(value);
      setStatus("ready");
    }).catch(() => { if (!controller.signal.aborted) setStatus("loadError"); });
    return () => controller.abort();
  }, [contact, attempt]);

  async function persist(value: string) {
    setStatus("saving");
    try {
      const result = await saveTone(contact, value);
      setSaved(result);
      setText(result);
      setStatus("done");
    } catch {
      setStatus("saveError");
    }
  }

  const busy = status === "saving";
  const dirty = text !== saved;
  return <div className="grid min-w-0 gap-2 rounded-md border border-line p-3 text-xs text-muted">
    <label htmlFor={id} className="font-medium text-txt">{t("toneLabel")}</label>
    <p id={`${id}-help`} className={styles.plain}>{label} · {t("toneHelp")}</p>
    {status === "loading" ? <p role="status">{t("toneLoading")}</p> : status === "loadError" ? <div className={styles.actions}>
      <span role="alert">{t("toneLoadError")}</span>
      <button type="button" className={styles.button} onClick={() => {
        setStatus("loading"); setAttempt((n) => n + 1);
      }}>{t("toneRetry")}</button>
    </div> : <>
      <textarea id={id} rows={2} className={styles.field} maxLength={1000} value={text} disabled={busy}
        aria-describedby={`${id}-help ${id}-status`} placeholder={t("toneExample")}
        onChange={(event) => { setText(event.target.value); setStatus("ready"); }} />
      <div className={styles.actions}>
        <button type="button" className={styles.primary} disabled={busy || !text.trim() || text.trim() === saved}
          onClick={() => void persist(text.trim())}>{t("toneSave")}</button>
        <button type="button" className={styles.button} disabled={busy || !saved}
          onClick={() => void persist("")}>{t("toneClear")}</button>
      </div>
      <p id={`${id}-status`} role="status">{busy ? t("toneSaving") : status === "saveError" ? t("toneSaveError")
        : dirty ? t("toneDirty") : saved ? t("toneSaved") : status === "done" ? t("toneCleared") : t("toneEmpty")}</p>
    </>}
  </div>;
}
