"use client";

import { useEffect, useId, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { WorkflowDef, WorkflowRun } from "@/lib/types";
import { ContextEditor } from "../ContextEditor";

export function RunConfirmation({ workflow, initialOverride, onClose, onRefresh, onStarted }: {
  workflow: WorkflowDef;
  initialOverride?: Record<string, unknown>;
  onClose: () => void;
  onRefresh: () => void;
  onStarted: (run: WorkflowRun) => void;
}) {
  const t = useTranslations("wf.runConfirm");
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const submitting = useRef(false);
  const titleId = useId();
  const [draft, setDraft] = useState<Record<string, unknown>>(() => initialOverride ?? {});
  const [invalid, setInvalid] = useState<Set<string>>(() => new Set());
  const [attempt, setAttempt] = useState(0);
  const [receipt, setReceipt] = useState<{
    draft: typeof draft;
    attempt: number;
    preview?: api.WorkflowRunPreview;
    error?: "stale" | "previewFailed";
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [submitError, setSubmitError] = useState<"stale" | "startFailed" | null>(null);
  const version = workflow.version ?? 1;
  const current = receipt?.draft === draft && receipt.attempt === attempt ? receipt : null;
  const preview = current?.preview;
  const error = submitError ?? current?.error;
  const invalidJson = invalid.size > 0;
  const canRun = !busy && !invalidJson && error !== "stale" && error !== "startFailed" && preview?.missing_inputs.length === 0;

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    heading.current?.focus();
    return () => element?.close();
  }, []);

  useEffect(() => {
    if (invalidJson) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const result = await api.previewWorkflowRun(workflow.id, {
          expected_version: version, context_override: draft,
        }, controller.signal);
        if (!controller.signal.aborted) setReceipt({ draft, attempt, preview: result });
      } catch (cause) {
        if (controller.signal.aborted) return;
        const status = (cause as { ginnoStatus?: number }).ginnoStatus;
        setReceipt({ draft, attempt, error: status === 409 || status === 404 ? "stale" : "previewFailed" });
      }
    }, 150);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [workflow.id, version, draft, invalidJson, attempt]);

  function close() {
    if (submitting.current) return;
    if (error === "stale" || error === "startFailed") onRefresh();
    dialog.current?.close();
    onClose();
  }

  async function submit() {
    if (!canRun || !preview || submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setSubmitError(null);
    try {
      const result = await api.triggerConfirmedWorkflowRun(workflow.id, {
        expected_version: preview.version, context_override: preview.effective_parameters,
      });
      if (!result.ok || result.run?.workflow_id !== workflow.id) throw new Error("Invalid workflow run receipt");
      dialog.current?.close();
      onStarted(result.run);
    } catch (cause) {
      const status = (cause as { ginnoStatus?: number }).ginnoStatus;
      setSubmitError(status === 409 || status === 404 ? "stale" : "startFailed");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  return (
    <dialog ref={dialog} aria-labelledby={titleId}
      onCancel={(event) => { event.preventDefault(); close(); }}
      className="m-auto max-h-[calc(100dvh_-_2rem)] w-[calc(100%_-_2rem)] max-w-lg overflow-y-auto rounded-xl border border-line2 bg-card p-0 text-txt shadow-2xl backdrop:bg-black/50">
      <div className="space-y-4 p-4 sm:p-5">
        <header>
          <h2 id={titleId} ref={heading} tabIndex={-1} className="text-[1rem] font-semibold text-txt">{t("title")}</h2>
          <p className="mt-1 break-words text-xs text-muted">{t("version", { name: workflow.name, version })}</p>
        </header>
        <fieldset disabled={busy || error === "stale" || error === "startFailed"} className="min-w-0">
          <ContextEditor dsl={workflow.dsl} initialOverride={initialOverride} onChange={setDraft} onValidityChange={(field, valid) => {
            setInvalid((previous) => {
              if (field === null) return new Set();
              const next = new Set(previous);
              if (valid) next.delete(field);
              else next.add(field);
              return next;
            });
          }} />
        </fieldset>
        {error && <p role="alert" className="text-xs text-red">{t(error)}</p>}
        {invalidJson ? <p role="alert" className="text-xs text-red">{t("invalidJson")}</p> : preview ? (
          <section aria-label={t("effective")} className="space-y-2 text-xs">
            {preview.missing_inputs.length > 0 && (
              <p role="status" className="break-words text-yellow">{t("missing", { list: preview.missing_inputs.join(", ") })}</p>
            )}
            <h3 className="font-medium">{t("effective")}</h3>
            <pre className="selectable whitespace-pre-wrap break-all rounded-md border border-line bg-base/30 p-2">{JSON.stringify(preview.effective_parameters, null, 2)}</pre>
          </section>
        ) : !error && <p role="status" className="text-xs text-muted">{t("checking")}</p>}
        <footer className="flex flex-wrap justify-end gap-2">
          <button type="button" disabled={busy} onClick={close} className="btn-press min-h-11 rounded-md border border-line2 px-3 text-xs hover:bg-card2 disabled:opacity-50">{t("cancel")}</button>
          {error === "previewFailed" && (
            <button type="button" onClick={() => setAttempt((n) => n + 1)} className="btn-press min-h-11 rounded-md border border-line2 px-3 text-xs hover:bg-card2">{t("retry")}</button>
          )}
          <button type="button" onClick={() => void submit()} disabled={!canRun} className="btn-press min-h-11 rounded-md bg-violet px-3 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50">{t(busy ? "starting" : "confirm")}</button>
        </footer>
      </div>
    </dialog>
  );
}
