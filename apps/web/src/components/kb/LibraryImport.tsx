"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { FolderOpen } from "lucide-react";
import * as api from "@/lib/runtime";
import type { WikiProbe } from "@/lib/api/knowledge";
import { isDesktop } from "@/lib/desktop";

export function LibraryImport({ initialPath, onImported, onCancel }: {
  initialPath?: string;
  onImported: (count: number) => void;
  onCancel?: () => void;
}) {
  const t = useTranslations("kb.import");
  const [path, setPath] = useState(initialPath || "");
  const [probe, setProbe] = useState<WikiProbe>();
  const [auto, setAuto] = useState<boolean>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const [desktop, setDesktop] = useState(false);
  useEffect(() => setDesktop(isDesktop()), []);

  function changePath(value: string) {
    setPath(value);
    setProbe(undefined);
    setAuto(undefined);
    setError("");
  }

  async function browse() {
    try {
      const { open } = await import("@tauri-apps/plugin-dialog");
      const dir = await open({ directory: true, multiple: false });
      if (typeof dir === "string") changePath(dir);
    } catch {
      setError(t("pickFailed"));
    }
  }

  async function inspect() {
    if (pending.current) return;
    if (!path.trim()) { setError(t("needPath")); return; }
    pending.current = true;
    setBusy(true);
    setError("");
    setProbe(undefined);
    try {
      const result = await api.kbWikiProbe(path.trim());
      if (!result.ok) { setError(t("detectFailed")); return; }
      setProbe(result);
      setAuto(undefined);
    } catch {
      setError(t("detectFailedNoRuntime"));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  async function connect() {
    if (pending.current || !probe?.vault_path) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await api.kbWikiImport(probe.vault_path, auto);
      if (result.ok) onImported(result.indexed ?? 0);
      else setError(result.error ? `${t("importFailed")} ${result.error}` : t("importFailed"));
    } catch {
      setError(t("importFailedNoRuntime"));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  const layout = probe?.detected;
  const skipped = Object.entries(probe?.skipped_formats || {}).sort(([a], [b]) => a.localeCompare(b));
  const button = "inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-line px-3 text-xs text-txt disabled:opacity-50";
  return (
    <section aria-labelledby="kb-import-title" className="mt-4 max-w-2xl space-y-3 rounded-xl border border-line bg-card p-4 text-sm">
      <h3 id="kb-import-title" className="font-semibold text-txt">{t("title")}</h3>
      <form onSubmit={event => { event.preventDefault(); void inspect(); }} className="space-y-1.5">
        <label htmlFor="kb-import-path" className="block text-xs text-txt">{t("folderPath")}</label>
        <div className="flex flex-wrap items-center gap-2">
          <input id="kb-import-path" autoComplete="off" className="field min-w-40 flex-1" disabled={busy}
            placeholder="/Users/…/Documents/Obsidian Vault" value={path} onChange={event => changePath(event.target.value)} />
          {desktop && <button type="button" className={button} onClick={() => void browse()} disabled={busy}>
            <FolderOpen aria-hidden size={14} />{t("chooseFolder")}
          </button>}
          <button type="submit" className={button} disabled={busy}>{t("previewScope")}</button>
        </div>
      </form>
      {probe && (
        <div className="space-y-2 rounded-lg border border-line bg-base/30 p-3 text-xs text-muted" role="region" aria-label={t("previewScope")}>
          <p className="font-semibold text-txt">{t("willIndex", { count: probe.indexed_pages ?? probe.total_md ?? 0 })}</p>
          <p>{t("scopeLocation", { path: probe.vault_path || path })}</p>
          {layout?.wiki_dir && <p>{t("wikiLocation", { path: layout.wiki_dir, count: probe.wiki_pages ?? 0 })}</p>}
          {layout?.raw_dir ? <p>{t("rawLocation", { path: layout.raw_dir, count: probe.raw_pages ?? 0 })}</p> : <p>{t("plainFolder")}</p>}
          {skipped.length > 0 && <p>{t("skippedFormats", { formats: skipped.map(([ext, count]) => `${ext} × ${count}`).join("、") })}</p>}
          <label className="flex items-center gap-2 text-txt">
            <input type="checkbox" disabled={busy} checked={auto ?? probe.auto_inject ?? false} onChange={event => setAuto(event.target.checked)} />
            {t("autoUse")}
          </label>
        </div>
      )}
      {error && <p role="alert" className="break-words text-xs text-red">{error}</p>}
      {busy && <p role="status" className="text-xs text-muted">{t("working")}</p>}
      <div className="flex flex-wrap gap-2">
        {probe && <button type="button" onClick={() => void connect()} className={`${button} border-violet bg-violet text-white`} disabled={busy}>{t("importAndIndex")}</button>}
        {onCancel && <button type="button" className={button} onClick={onCancel} disabled={busy}>{t("cancel")}</button>}
      </div>
    </section>
  );
}
