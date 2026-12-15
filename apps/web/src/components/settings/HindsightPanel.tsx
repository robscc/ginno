"use client";

import { useEffect, useState } from "react";
import { Database, ExternalLink, RefreshCw } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { getHindsightStatus, openLinkExternal, type HindsightStatus } from "@/lib/api/knowledge";

export function HindsightPanel() {
  const locale = useLocale();
  const t = useTranslations("settings.memory.hindsight");
  const [revision, setRevision] = useState(0);
  const [status, setStatus] = useState<HindsightStatus | null>(null);
  useEffect(() => {
    let live = true;
    getHindsightStatus().then(data => {
      if (live) setStatus(data);
    }).catch(() => {
      if (live) setStatus({ state: "unavailable" });
    });
    return () => { live = false; };
  }, [revision]);

  const dashboard = status?.dashboard;
  const connected = status?.state === "connected";
  const last = connected && status.last_write ? new Date(status.last_write) : null;
  return (
    <section aria-label="Hindsight" className="mt-5 rounded-xl border border-line bg-card p-4" data-testid="hindsight-status">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="flex items-center gap-2 font-semibold text-txt"><Database size={16} aria-hidden />Hindsight</h3>
        <span role="status" className={`text-xs ${connected ? "text-txt" : "text-muted"}`}>
          {connected && <span aria-hidden className="mr-1.5 inline-block h-2 w-2 rounded-full bg-emerald-500" />}
          {t(status?.state ?? "loading")}
        </span>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <button type="button" title={t("refresh")} aria-label={t("refresh")} disabled={!status}
            onClick={() => { setStatus(null); setRevision(n => n + 1); }}
            className="rounded-md p-2 text-muted hover:bg-card2 hover:text-txt disabled:opacity-50">
            <RefreshCw aria-hidden size={15} className={!status ? "motion-safe:animate-spin" : ""} />
          </button>
          {dashboard && <button type="button" onClick={() => openLinkExternal(dashboard, true)}
            className="flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">
            {t("open")}<ExternalLink size={13} aria-hidden />
          </button>}
        </div>
      </div>
      {status?.bank && <dl className="mt-3 grid grid-cols-2 gap-3 border-t border-line pt-3 text-xs text-muted lg:grid-cols-4">
        <div><dt>{t("bank")}</dt><dd className="mt-1 break-all font-mono text-txt">{status.bank}</dd></div>
        <div><dt>{t("memories")}</dt><dd className="mt-1 font-semibold tabular-nums text-txt">{connected ? status.memories.toLocaleString(locale) : "—"}</dd></div>
        <div><dt>{t("observations")}</dt><dd className="mt-1 font-semibold tabular-nums text-txt">{connected ? status.observations.toLocaleString(locale) : "—"}</dd></div>
        <div><dt>{t("lastWrite")}</dt><dd className="mt-1 text-txt">{last && Number.isFinite(last.getTime()) ? last.toLocaleString(locale) : "—"}</dd></div>
      </dl>}
      {status && !dashboard && status.state !== "invalid_config" && <p className="mt-2 break-words text-xs text-muted">{t("configure")}</p>}
    </section>
  );
}
