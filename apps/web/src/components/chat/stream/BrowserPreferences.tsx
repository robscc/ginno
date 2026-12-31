"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { type BrowserChoice, type BrowserSettings, readBrowserSettings, saveBrowserSettings } from "@/lib/browserPreferences";

export function BrowserPreferences({ sid, disabled, refresh, onOpen }: {
  sid: string; disabled: boolean; refresh: number; onOpen: () => void;
}) {
  const t = useTranslations("chat.browserPreferences");
  const [view, setView] = useState<BrowserSettings>();
  const [feedback, setFeedback] = useState<"saved" | "conflict" | "offline">();
  const [busy, setBusy] = useState(false);
  const current = useRef(0);
  useEffect(() => {
    const id = ++current.current;
    setFeedback(undefined);
    setBusy(true);
    readBrowserSettings(sid).then(value => {
      if (id === current.current) setView(value);
    }).catch(() => {
      if (id === current.current) { setView(undefined); setFeedback("offline"); }
    }).finally(() => { if (id === current.current) setBusy(false); });
    return () => { if (current.current === id) current.current = id + 1; };
  }, [sid, refresh]);

  async function save(backend: BrowserChoice, patch?: Partial<Pick<BrowserSettings, "reveal" | "background" | "share_login" | "auto_control">>) {
    if (busy || disabled || !view) return;
    const id = ++current.current;
    setBusy(true);
    setFeedback(undefined);
    try {
      const next = await saveBrowserSettings(sid, {
        backend, revision: view.revision, reveal: view.reveal,
        background: view.background, share_login: view.share_login, ...patch,
      });
      if (id !== current.current) return;
      setView(next);
      setFeedback("saved");
    } catch (error) {
      if (id !== current.current) return;
      setFeedback(error instanceof Error && error.message === "409" ? "conflict" : "offline");
      const next = await readBrowserSettings(sid).catch(() => undefined);
      if (id === current.current) setView(next);
    } finally {
      if (id === current.current) setBusy(false);
    }
  }

  return <fieldset disabled={busy || disabled} aria-busy={busy}
    className="my-2 min-w-0 space-y-1.5 rounded-lg bg-panel p-2 text-body text-txt">
    {view && <>
      <label className="flex flex-wrap items-center gap-x-3 gap-y-1 font-medium">
        {t("label")}
        <select className="ui-control min-w-0 max-w-full flex-1 border border-line2 bg-card disabled:opacity-60"
          value={view.backend} onChange={e => void save(e.target.value as BrowserChoice)}>
          <option value="auto">{t("auto")} · {t(view.auto)}</option>
          <option value="embedded" disabled={!view.embedded}>{t("embedded")}{!view.embedded && ` (${t("unavailable")})`}</option>
          <option value="extension">{t("extension")}{!view.extension && ` (${t("disconnected")})`}</option>
          <option value="profile" disabled={!view.profile}>{t("profile")}{!view.profile && ` (${t("unavailable")})`}</option>
        </select>
      </label>
      {!view.enabled || !view[view.effective] ? <p className="text-muted">{t(view.enabled ? "unavailableHint" : "off")}</p> : null}
      {view.effective === "embedded" && (["auto_control", "reveal", "background", "share_login"] as const).map(key => (
        <label key={key} className="flex min-h-ui-control cursor-pointer items-center gap-2">
          <input type="checkbox" className="accent-[rgb(var(--accent))]" checked={!!view[key]}
            disabled={key === "auto_control" && (!view.embedded || !view.enabled) && !view.auto_control}
            onChange={e => { if (e.nativeEvent.isTrusted) void save(view.backend, { [key]: e.target.checked }); }} />{t(key)}
        </label>
      ))}
      {view.effective === "embedded" && view.background && <p className="text-muted">{t("backgroundScope")}</p>}
      {view.effective === "embedded" && <p className="text-muted">{t("autoScope")}</p>}
      <p className="text-muted">{t(view.effective === "embedded" ? "foreground" : "external")}</p>
      {view.effective === "embedded" && view.embedded && <button type="button" className="ui-action text-violet hover:bg-hover" onClick={() => {
        onOpen();
        window.dispatchEvent(new CustomEvent("ginno:reveal-browser", { detail: sid }));
      }}>{t("openPane")}</button>}
    </>}
    {busy ? <p role="status">{t("loading")}</p> : feedback &&
      <p role={feedback === "saved" ? "status" : "alert"}>{t(feedback)}</p>}
  </fieldset>;
}
