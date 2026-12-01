"use client";

import { useEffect, useId, useRef, useState } from "react";
import { Braces, ChevronDown, ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { getCodeModeRun, type CodeModeRunDetail } from "@/lib/api/sessions";
import { activeCodeModeStep, mergeCodeModeSteps } from "../codeModeStream";
import { DiffView } from "./diffView";
import type { Block, CodeModeStep } from "./types";

const EMPTY_STEPS: CodeModeStep[] = [];
const pre = "max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md bg-base/60 p-2 font-mono text-[11px] text-txt";

function shellInfo(step: CodeModeStep) {
  // Earlier sidecars include this structured receipt on the first preview line.
  const firstLine = step.outputPreview?.split("\n", 1)[0];
  let receipt: { exit_code?: number; timed_out?: boolean } | undefined;
  if (firstLine?.startsWith("{")) {
    try { receipt = JSON.parse(firstLine); } catch { /* A truncated preview is still shown intact. */ }
  }
  return { exit: step.exitCode ?? receipt?.exit_code, timeout: step.timedOut ?? receipt?.timed_out };
}

function InnerStep({ step }: { step: CodeModeStep }) {
  const t = useTranslations("chat.codeMode");
  const shell = step.name === "bash" ? shellInfo(step) : undefined;
  const status = step.status === "waiting_approval" ? "waiting" : step.status === "denied" ? "denied"
    : step.status === "unknown" || step.status === "execution_uncertain" ? "uncertain"
    : step.status === "stopped" ? "interrupted" : activeCodeModeStep(step.status) ? "running"
    : step.status === "ok" || step.status === "takeover" ? "success" : "failed";
  return (
    <li data-code-mode-step={step.innerCallId} className="min-w-0 rounded-lg border border-line/70 px-2.5 py-2">
      <div className="flex flex-wrap items-baseline gap-x-2 text-xs">
        <code className="font-medium text-txt">{step.name}</code>
        <span className="text-muted">{t(status)}</span>
        {typeof shell?.exit === "number" && <span className="text-muted">{t("exitCode", { code: shell.exit })}</span>}
        {shell?.timeout && <span className="text-yellow">{t("timedOut")}</span>}
      </div>
      {step.argsPreview && <pre className={`${pre} mt-1.5`}>{step.argsPreview}</pre>}
      {step.outputPreview ? <pre className={`${pre} mt-1.5`}>{step.outputPreview}</pre> : (
        (step.stdoutPreview || step.stderrPreview) && (
          <pre className={`${pre} mt-1.5`}>{[step.stdoutPreview, step.stderrPreview].filter(Boolean).join("\n")}</pre>
        )
      )}
      {(step.dataPartial || step.previewTruncated) && <div className="mt-1 text-[11px] text-yellow">
        {step.dataPartial && <p>{t("dataPartial")}</p>}
        {step.previewTruncated && <p>{t("previewTruncated")}</p>}
      </div>}
      {(typeof step.diff === "string" ? step.diff : step.diff?.text) && step.diff && <details className="mt-1.5 text-xs text-muted">
        <summary className="cursor-pointer">{t("diff")}</summary>
        {typeof step.diff === "string" ? <pre className={`${pre} mt-1`}>{step.diff}</pre> : <DiffView diff={step.diff} />}
      </details>}
    </li>
  );
}

export function CodeModeBlock({ block, sessionId }: {
  block: Extract<Block, { kind: "tool" }>; sessionId?: string | null;
}) {
  const t = useTranslations("chat.codeMode");
  const detailsId = useId();
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState<CodeModeRunDetail>();
  const [loading, setLoading] = useState(false);
  const [failedRead, setFailedRead] = useState(false);
  const [retry, setRetry] = useState(0);
  const requested = useRef<string>();
  const { codeMode: header, pending } = block;
  const runId = header?.runId;
  const parentId = block.id;
  const revision = header?.revision ?? 0;
  const steps = mergeCodeModeSteps(detail?.innerCalls ?? EMPTY_STEPS, detail?.revision ?? -1, block.codeModeSteps ?? EMPTY_STEPS);
  const count = Math.max(header?.innerCount ?? 0, detail?.innerCount ?? 0);
  const detailFinished = detail?.result !== undefined || detail?.error !== undefined;
  const gap = (block.codeModeGapRevision ?? 0) > (detail?.revision ?? 0) || steps.length < count || (!pending && steps.some(step => activeCodeModeStep(step.status)));
  const needsDetail = !detail || (revision > detail.revision && (gap || (!pending && !detailFinished)));
  const readKey = `${revision}/${retry}`;
  const canRead = Boolean(header?.detailAvailable && sessionId && runId);

  useEffect(() => {
    if (!open || !canRead || !sessionId || !runId || !needsDetail || loading || requested.current === readKey) return;
    requested.current = readKey;
    setLoading(true);
    setFailedRead(false);
    void getCodeModeRun(sessionId, runId).then(value => {
      if (value.runId !== runId || value.parentToolCallId !== parentId) throw new Error("Mismatched Code Mode run");
      setDetail(current => current && current.revision > value.revision ? current : value);
    }).catch(() => setFailedRead(true)).finally(() => setLoading(false));
  }, [open, canRead, sessionId, runId, parentId, needsDetail, loading, readKey]);

  const activeStep = steps.at(-1);
  const waiting = activeStep?.status === "waiting_approval" ||
    (!activeStep && (header?.status === "waiting_approval" || detail?.status === "waiting_approval"));
  const status = !pending ? block.content.trim() === "(interrupted)" ? "interrupted" : block.failed ? "failed" : "success"
    : waiting ? "waiting" : "running";
  const latestHeader = detail && detail.revision >= revision ? detail : header;
  const zeroCallLabel = count === 0 && latestHeader
    ? status === "failed" ? "noCallsStarted"
      : status === "success" && latestHeader.purePython ? "purePython" : undefined
    : undefined;
  const detailResult = detail?.result ?? detail?.error;
  const result = detailResult !== undefined && (detail?.revision ?? 0) >= revision ? detailResult
    : pending ? detailResult : block.content;
  return (
    <div data-code-mode-run={runId ?? ""} className="my-1.5 min-w-0 rounded-lg border border-line bg-surface/40"
      data-operation-state={status === "waiting" ? "waiting" : undefined}>
      <button type="button" aria-expanded={open} aria-controls={detailsId} onClick={() => setOpen(value => !value)}
        className="flex w-full flex-wrap items-center gap-x-2 gap-y-1 rounded-lg px-3 py-2 text-left text-xs hover:bg-hover focus-visible:outline focus-visible:outline-violet">
        <Braces size={15} aria-hidden="true" className="text-violet" />
        <span className="font-medium text-txt">{t("title")}</span>
        <span className="text-muted">{t(status)}</span>
        <span className="text-muted">{zeroCallLabel ? t(zeroCallLabel) : t("count", { count })}</span>
        {open ? <ChevronDown size={14} aria-hidden="true" className="ml-auto text-muted" />
          : <ChevronRight size={14} aria-hidden="true" className="ml-auto text-muted" />}
      </button>
      <div id={detailsId} hidden={!open} className="space-y-3 border-t border-line/70 px-3 py-2.5">
        {open && <>
          {loading && <p role="status" className="text-xs text-muted">{t("loading")}</p>}
          {failedRead && <div className="flex gap-2 text-xs text-muted">
            <span role="status">{t("loadFailed")}</span>
            <button type="button" className="text-violet hover:underline" onClick={() => setRetry(n => n + 1)}>{t("retry")}</button>
          </div>}
          {!canRead && (!pending || runId) && <p className="text-xs text-muted">{t("unrecorded")}</p>}
          {detail && <div>
            <h4 className="mb-1 text-xs font-medium text-txt">{t(detail.effectiveCode === undefined ? "python" : "effectivePython")}</h4>
            <pre data-code-mode-python className={pre}><code>{detail.effectiveCode ?? detail.code}</code></pre>
            {detail.effectiveCode !== undefined && <details className="mt-1.5 text-xs text-muted">
              <summary className="cursor-pointer">{t("submittedPython")}</summary>
              <pre className={`${pre} mt-1`}><code>{detail.code}</code></pre>
            </details>}
          </div>}
          {!detail && pending && (block.argsPreview || block.argsStream) && (
            <pre className={pre}>{block.argsPreview || block.argsStream}</pre>
          )}
          {steps.length > 0 && <div>
            <h4 className="mb-1 text-xs font-medium text-txt">{t("steps")}</h4>
            <ol className="space-y-1.5">{steps.map(step => <InnerStep key={step.innerCallId} step={step} />)}</ol>
          </div>}
          {result !== undefined && <div>
            <h4 className="mb-1 text-xs font-medium text-txt">{t("result")}</h4>
            <pre data-code-mode-result className={pre}>{result}</pre>
          </div>}
        </>}
      </div>
    </div>
  );
}
