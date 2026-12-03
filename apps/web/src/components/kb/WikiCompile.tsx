"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { Hammer } from "lucide-react";
import * as api from "@/lib/runtime";
import type { WikiCompileReport } from "@/lib/api/knowledge";

const reasons = ["source_unreadable", "draft_missing", "invalid_draft", "source_changed",
  "page_changed", "document_path_changed", "write_failed"] as const;

export function WikiCompile({ open, onToggle, onPublished, onPage }: {
  open: boolean;
  onToggle: () => void;
  onPublished: () => void;
  onPage: (path: string) => void;
}) {
  const t = useTranslations("kb.compile");
  const router = useRouter();
  const [plan, setPlan] = useState<Awaited<ReturnType<typeof api.kbWikiCompilePreview>>>();
  const [error, setError] = useState("");
  const [runId, setRunId] = useState("");
  const [status, setStatus] = useState("");
  const [report, setReport] = useState<WikiCompileReport>();
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const running = status === "running" || status === "pending";

  useEffect(() => {
    if (runId) return;
    let active = true;
    setPlan(undefined);
    setError("");
    api.kbWikiCompilePreview().then(result => {
      if (active) setPlan(result);
    }).catch(() => { if (active) setError(t("previewFailed")); });
    return () => { active = false; };
  }, [open, runId, t]);

  useEffect(() => {
    if (!runId) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    let attempts = 0;
    async function poll() {
      try {
        const response = await api.kbWikiCompileStatus(runId);
        if (!active) return;
        if (!response.ok) throw new Error(response.error);
        setError("");
        const state = response.status || "running";
        setStatus(state);
        setReport(response.report);
        if (state === "done") {
          if (response.report) { onPublished(); return; }
          // The run status may settle just before the checkpoint is readable.
          if (++attempts >= 5) { setError(t("reportMissing")); return; }
        }
        if (["failed", "cancelled", "interrupted"].includes(state)) {
          setError(response.error || t("runFailed"));
          return;
        }
      } catch {
        if (active) setError(t("statusFailed"));
      }
      if (active) timer = setTimeout(poll, 1000);
    }
    void poll();
    return () => { active = false; clearTimeout(timer); };
  }, [runId, onPublished, t]);

  async function start(only?: string) {
    if (pending.current || running || status === "paused") return;
    pending.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await api.triggerWorkflowRun("wiki-compile", only ? { only: [only] } : undefined);
      if (!result.ok || !result.run?.id) { setError(t("startFailed")); return; }
      setReport(undefined);
      setStatus("running");
      setRunId(result.run.id);
    } catch {
      setError(t("startFailed"));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  const pendingCount = runId ? report?.remaining ?? 0 : plan?.pending ?? 0;
  const button = "inline-flex min-h-8 items-center gap-1.5 rounded-lg border border-line px-3 text-xs font-medium text-txt disabled:opacity-50";
  return (
    <>
      <button type="button" aria-expanded={open} onClick={onToggle} className={`${button} ${pendingCount > 0 || running ? "border-violet/50 bg-violet/10 text-violet" : ""}`}>
        <Hammer aria-hidden size={14} />{t("open")}{pendingCount > 0 && <span>{pendingCount}</span>}
      </button>
      {open && <section className="absolute inset-x-0 top-full z-10 mt-2 space-y-2 rounded-xl border border-line bg-card p-4 text-xs shadow-lg" aria-label={t("open")}>
        {!runId && !plan && !error && <p role="status">{t("loading")}</p>}
        {!runId && plan && (plan.ok ? <>
          <p role="status" className="font-semibold text-txt">{t("pending", { count: plan.pending })}</p>
          <p className="break-words text-muted">{t("directories", { raw: plan.raw_dir, wiki: plan.wiki_dir })}</p>
          {!!plan.files.length && <ul className="max-h-28 space-y-1 overflow-y-auto text-muted">
            {plan.files.map(file => <li key={file.path} className="break-all">{file.path}</li>)}
          </ul>}
          {plan.pending > 0 && <button type="button" disabled={busy} className={button} onClick={() => void start()}>{t("start")}</button>}
        </> : <p role="status" className="text-muted">{t("requiresDirectories")}{" "}
          <Link href="/settings/knowledge" className="text-violet underline">{t("settings")}</Link>
        </p>)}
        {error && <p role="alert" className="break-words text-red">{error}</p>}
        {runId && <>
          <button type="button" className="text-violet underline" onClick={() => {
            const hash = `#wf=wiki-compile&tab=run&run=${encodeURIComponent(runId)}`;
            try { sessionStorage.setItem("ginno:studio-deeplink", hash); } catch { /* hash fallback */ }
            router.push(`/workflows${hash}`);
          }}>{t("details")}</button>
          {running && <p role="status">{t("running")}</p>}
          {status === "paused" && <p role="status">{t("paused")}</p>}
        </>}
        {report && <>
          <p role="status" className="font-semibold text-txt">{t("result", { written: report.written?.length ?? 0, failed: report.failed?.length ?? 0 })}</p>
          {report.index && <p className="text-muted">{t(`index.${report.index.status}`, { path: report.index.path ?? "" })}</p>}
          {!!report.remaining && <p className="text-muted">{t("remaining", { count: report.remaining })}</p>}
          {!!report.broken?.length && <p className="text-muted">{t("broken", { count: report.broken.length })}</p>}
          <ul className="max-h-40 space-y-1 overflow-y-auto">
            {report.written?.map(item => <li key={item.doc}>
              <button type="button" className="break-all text-left text-violet underline" onClick={() => onPage(item.page)}>{item.page}</button>
            </li>)}
            {report.failed?.map(item => <li key={item.doc} className="flex flex-wrap items-center gap-2">
              <span className="break-all text-muted">{item.doc} · {t(`reasons.${reasons.find(reason => reason === item.reason) ?? "write_failed"}`)}</span>
              <button type="button" className={button} disabled={busy} onClick={() => void start(item.doc)}>{t("retryFile")}</button>
            </li>)}
          </ul>
        </>}
        {runId && !running && status !== "paused" && <button type="button" className={button} onClick={() => {
          setRunId(""); setReport(undefined); setStatus(""); setError("");
        }}>{t("inspectAgain")}</button>}
      </section>}
    </>
  );
}
