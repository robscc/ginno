"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import {
  delegatedErrorCode, getDelegatedInstall, installStages, startDelegatedInstall, startDelegatedUpdate,
  type DelegatedInstall, type DelegatedPlugin,
} from "@/lib/api/delegatedConnectors";
import { action, inputClass, primary, validInstallUrl } from "./delegatedPresentation";

type Stage = (typeof installStages)[number] | "account_binding" | "history_read";
export function DelegatedStages({ order, stages, label, stageLabels }: {
  order: readonly Stage[];
  stages: Partial<Record<Stage, "waiting" | "running" | "passed" | "failed">>;
  label: string;
  stageLabels?: Partial<Record<Stage, string>>;
}) {
  const t = useTranslations("conn.delegated");
  return <ol aria-label={label} className="divide-y divide-line rounded-lg border border-line text-xs">
    {order.map((key) => {
      const phase = stages[key];
      return <li key={key} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 px-3 py-2">
        <span>{stageLabels?.[key] ?? t(`stage.${key}`)}</span>
        {phase && <span className={phase === "failed" ? "text-red" : phase === "passed" ? "text-green" : "text-muted"}>
          {t(`phase.${phase}`)}
        </span>}
      </li>;
    })}
  </ol>;
}

export function useDelegatedErrorText() {
  const t = useTranslations("conn.delegated");
  return (code: string | null) => {
    const key = `error.${code}` as Parameters<typeof t>[0];
    return code && t.has(key) ? t(key) : t("error.generic");
  };
}

export function DelegatedInstallDialog({ onClose, onInstalled, update }: {
  onClose: (id?: string) => void;
  onInstalled: () => void;
  update?: DelegatedPlugin;
}) {
  const t = useTranslations("conn.delegated");
  const errorText = useDelegatedErrorText();
  const dialog = useRef<HTMLDialogElement>(null);
  const urlField = useRef<HTMLInputElement>(null);
  const submit = useRef<HTMLButtonElement>(null);
  const done = useRef<HTMLButtonElement>(null);
  const [url, setUrl] = useState(update?.url ?? "");
  const [job, setJob] = useState<DelegatedInstall | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pollError, setPollError] = useState(false);
  const jobId = job?.state === "running" ? job.id : null;
  const busy = starting || (!!jobId && !pollError);
  const succeeded = job?.state === "succeeded";
  const activeStage = job?.state === "running" && installStages.find((key) => job.stages[key] === "running");
  const urlError = error === "INVALID_GIT_URL" || error === "ALREADY_INSTALLED";
  const shownError = error ?? job?.error ?? (job?.state === "failed" ? "INSTALL_FAILED" : null);

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    (update ? submit.current : urlField.current)?.focus();
    return () => element?.close();
  }, [update]);

  useEffect(() => {
    if (!jobId || pollError) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll(id: string) {
      try {
        const next = await getDelegatedInstall(id, controller.signal);
        if (controller.signal.aborted) return;
        setJob(next);
        if (next.state === "running") timer = setTimeout(() => void poll(id), 500);
      } catch (cause) {
        if (controller.signal.aborted) return;
        const code = delegatedErrorCode(cause);
        if (code === "INSTALL_NOT_FOUND") {
          setJob(null);
          setError(code);
          onInstalled();
        } else {
          setPollError(true);
        }
      }
    }
    timer = setTimeout(() => void poll(jobId), 500);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [jobId, pollError, onInstalled]);

  useEffect(() => {
    if (succeeded) {
      onInstalled();
      done.current?.focus();
    } else if (urlError) {
      urlField.current?.focus();
    } else if (shownError || pollError) {
      submit.current?.focus();
    }
  }, [succeeded, shownError, pollError, urlError, onInstalled]);

  function close(id?: string) {
    dialog.current?.close();
    onClose(id);
  }

  async function install(event: FormEvent) {
    event.preventDefault();
    if (busy || succeeded) return;
    if (jobId && pollError) {
      setPollError(false);
      return;
    }
    if (!update && !validInstallUrl(url.trim())) {
      setError("INVALID_GIT_URL");
      urlField.current?.focus();
      return;
    }
    setStarting(true);
    setJob(null);
    setError(null);
    // Keep the action focused while awaiting the first response. aria-disabled blocks re-submit.
    submit.current?.focus();
    try {
      setJob(update
        ? await startDelegatedUpdate(update.manifest.id, update.revision)
        : await startDelegatedInstall(url.trim()));
    } catch (cause) {
      setError(delegatedErrorCode(cause) ?? "INSTALL_REQUEST_FAILED");
    } finally {
      setStarting(false);
    }
  }

  return <dialog ref={dialog} aria-labelledby="delegated-install-title"
    className="m-auto max-h-[calc(100dvh-1.5rem)] w-[calc(100%-1.5rem)] max-w-lg overflow-y-auto rounded-xl border border-line bg-panel p-4 text-txt shadow-xl backdrop:bg-black/45 sm:p-5"
    onCancel={(event) => { event.preventDefault(); if (!busy) close(succeeded ? job.plugin_id ?? undefined : undefined); }}>
    <form className="space-y-3" noValidate onSubmit={(event) => void install(event)}>
      <h2 id="delegated-install-title" className="text-sm font-semibold">{t(update ? "updateFromGit" : "installFromGit")}</h2>
      <div className="space-y-1.5">
        <label className="block text-xs" htmlFor="delegated-git-url">{t("gitUrl")}</label>
        <input ref={urlField} id="delegated-git-url" className={inputClass} value={url} type="url" required
          placeholder="https://github.com/owner/repo.git" autoComplete="off" spellCheck={false} maxLength={512}
          readOnly={!!update || busy || !!jobId || succeeded} aria-invalid={urlError || undefined}
          aria-describedby={urlError ? "delegated-git-hint delegated-git-error" : "delegated-git-hint"}
          onChange={(event) => { setUrl(event.target.value); setError(null); setJob(null); }} />
        <p id="delegated-git-hint" className="text-xs text-muted">{t(update ? "updateHint" : "gitHint")}</p>
        {urlError && <p id="delegated-git-error" role="alert" className="text-xs text-red">{errorText(error)}</p>}
      </div>
      {job && <DelegatedStages order={installStages} stages={job.stages} label={t("installProgress")} />}
      <p role="status" className="text-xs text-muted empty:hidden">
        {succeeded ? t(update ? "updateSucceeded" : "installSucceeded") : starting ? t(update ? "updateStarting" : "installStarting") : busy ? activeStage ? t("installCurrentStage", { stage: t(`stage.${activeStage}`) }) : t("installRunning") : ""}
      </p>
      {pollError && <p role="alert" className="text-xs text-red">{t("pollInterrupted")}</p>}
      {shownError && !urlError && <p role="alert" className="text-xs text-red">{errorText(shownError)}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        {succeeded ? <button ref={done} className={primary} type="button" onClick={() => close(job.plugin_id ?? undefined)}>{t("done")}</button> : <>
          <button className={action} type="button" disabled={busy} onClick={() => close()}>{t("cancel")}</button>
          <button ref={submit} className={primary} type="submit" aria-disabled={busy}>
            {pollError ? t("retryPoll") : update ? t("update") : shownError ? t("retryInstall") : t("install")}
          </button>
        </>}
      </div>
    </form>
  </dialog>;
}
