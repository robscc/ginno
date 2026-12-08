"use client";

import { useFormatter, useTranslations } from "next-intl";
import { useRunStatusLabel } from "@/components/chat/RunBlocks";
import type { WorkflowRun } from "@/lib/types";

const TERMINAL = new Set(["done", "failed", "cancelled", "interrupted"]);
const ACTION = "btn-press rounded-md border border-line2 px-2.5 py-1 text-txt hover:bg-card2 max-lg:min-h-11";

export function LatestRunSummary({ run, loading, unavailable, onOpen, onReuse }: {
  run?: WorkflowRun;
  loading: boolean;
  unavailable: boolean;
  onOpen: (run: WorkflowRun, approval: boolean) => void;
  onReuse: (inputs: Record<string, unknown>) => void;
}) {
  const t = useTranslations("wf.latestRun");
  const format = useFormatter();
  const statusLabel = useRunStatusLabel();
  const started = run && new Date(run.started * 1000);
  const approval = run?.status === "paused" &&
    (run.pending_interrupt?.kind === "human" || run.pending_interrupt?.kind === "supervisor");
  const failure = run?.status === "failed" || run?.status === "interrupted";
  const inputs = run && TERMINAL.has(run.status) ? run.context_override : null;

  return (
    <section aria-label={t("title")} className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-line bg-panel px-3 py-1.5 text-xs text-muted">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5" aria-live="polite">
        <span className="font-medium text-txt">{t("title")}</span>
        {run ? (
          <>
            <span>{statusLabel(run.status)}</span>
            {started && Number.isFinite(started.getTime()) && (
              <time dateTime={started.toISOString()}>{format.dateTime(started, { dateStyle: "medium", timeStyle: "short" })}</time>
            )}
            <span className="rounded border border-line2 px-1 font-mono text-[10px]">v{run.dsl_version ?? "?"}</span>
          </>
        ) : <span>{t(unavailable ? "unavailable" : loading ? "loading" : "never")}</span>}
      </div>
      {run && !loading && (approval || failure || inputs) && (
        <div className="flex flex-wrap gap-1.5">
          {(approval || failure) && (
            <button type="button" className={ACTION} onClick={() => onOpen(run, approval)}>
              {t(approval ? "approve" : "failure")}
            </button>
          )}
          {inputs && <button type="button" className={ACTION} onClick={() => onReuse(inputs)}>{t("reuse")}</button>}
        </div>
      )}
    </section>
  );
}
