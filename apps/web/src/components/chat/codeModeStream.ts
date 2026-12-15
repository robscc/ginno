import type { Block, CodeModeHeader, CodeModeStep } from "./blocks/types";

type Frame = { event: string; [key: string]: unknown };
type Tool = Extract<Block, { kind: "tool" }>;

export function codeModeParent(block: Tool) {
  return block.executionMode === "code_mode";
}

function phase(event: string) {
  return event === "repl.inner.end" ? 3 : event === "repl.inner.update" ? 2 : 1;
}

export function activeCodeModeStep(status: string | undefined) {
  return status === undefined || ["requested", "consulting", "authorized", "executing", "waiting_approval"].includes(status);
}

/** Keep independent step clocks: a later step can arrive before an earlier one. */
export function mergeCodeModeSteps(
  saved: CodeModeStep[], revision: number, live: CodeModeStep[],
): CodeModeStep[] {
  const merged = new Map(saved.map((step) => [step.innerCallId, step]));
  for (const step of live) {
    const snapshot = merged.get(step.innerCallId);
    if (!snapshot || (step.revision ?? 0) > revision) {
      merged.set(step.innerCallId, { ...snapshot, ...step });
    }
  }
  return [...merged.values()].sort((a, b) => a.sequence - b.sequence);
}

export function applyCodeModeFrame(blocks: Block[], ev: Frame): Block[] | undefined {
  const inner = ev.event.startsWith("repl.inner.");
  if (!inner && !ev.event.startsWith("tool.")) return undefined;
  const parentId = inner ? ev.parentToolCallId : ev.id;
  const requestId = typeof ev.requestId === "string" ? ev.requestId : undefined;
  const header = ev.codeMode as CodeModeHeader | undefined;
  const runId = header?.runId ?? ev.runId;
  if (!inner && ev.executionMode !== "code_mode") {
    // A preliminary ordinary tool.start can be replayed after native promotion.
    if (ev.event === "tool.start" && parentId && blocks.some(b => b.kind === "tool" &&
      b.id === parentId && b.requestId === requestId && codeModeParent(b))) return blocks;
    return undefined;
  }
  if (typeof parentId !== "string" || (inner && (typeof runId !== "string" ||
    typeof ev.innerCallId !== "string" || typeof ev.sequence !== "number" || typeof ev.name !== "string"))) return blocks;
  const index = blocks.findIndex(b => b.kind === "tool" && b.id === parentId &&
    (typeof runId === "string" && b.codeMode?.runId === runId));
  const provisionalIndex = index < 0 ? blocks.findLastIndex(b => b.kind === "tool" &&
    b.id === parentId && !b.codeMode && (b.pending || codeModeParent(b)) && (!requestId || !b.requestId || requestId === b.requestId)) : index;
  const previous = provisionalIndex >= 0 ? blocks[provisionalIndex] as Tool : undefined;
  const finished = ev.event === "tool.end";
  const revision = header?.revision ?? (typeof ev.runRevision === "number" ? ev.runRevision : 0);
  const oldHeader = previous?.codeMode;
  const stale = revision < (oldHeader?.revision ?? 0);
  const next: Tool = {
    kind: "tool", id: parentId, name: "repl", content: "", pending: true,
    ...previous, executionMode: "code_mode",
    ...(requestId && !previous?.requestId ? { requestId } : {}),
  };
  if (oldHeader?.detailAvailable && revision > oldHeader.revision + 1) {
    next.codeModeGapRevision = revision;
  }
  if (typeof runId === "string") {
    const count = header?.innerCount ?? (typeof ev.innerCount === "number" ? ev.innerCount : 0);
    next.codeMode = {
      runId, revision: Math.max(revision, oldHeader?.revision ?? 0),
      innerCount: Math.max(count, oldHeader?.innerCount ?? 0, inner ? ev.sequence as number : 0),
      detailAvailable: (stale ? oldHeader?.detailAvailable : header?.detailAvailable) ?? oldHeader?.detailAvailable ?? true,
      status: (stale ? oldHeader?.status : header?.status) ?? oldHeader?.status,
      ...((stale ? oldHeader?.purePython : header?.purePython) ? { purePython: true } : {}),
    };
  }
  if (inner) {
    const steps = next.codeModeSteps ?? [];
    const old = steps.find(s => s.innerCallId === ev.innerCallId);
    const framePhase = phase(ev.event);
    if (!old || (revision >= (old.revision ?? 0) && framePhase >= (old.phase ?? 0))) {
      const { status, evidence, argsPreview, outputPreview, previewTruncated, dataPartial, diff,
        exitCode, timedOut, stdoutPreview, stderrPreview } = ev as Partial<CodeModeStep>;
      const fields = { status, evidence, argsPreview, outputPreview, previewTruncated, dataPartial, diff,
        exitCode, timedOut, stdoutPreview, stderrPreview };
      const step: CodeModeStep = {
        ...old, ...Object.fromEntries(Object.entries(fields).filter(([, value]) => value !== undefined)),
        innerCallId: ev.innerCallId as string, name: ev.name as string, sequence: ev.sequence as number,
        revision, phase: framePhase,
      };
      next.codeModeSteps = [...steps.filter(s => s !== old), step];
    }
  }
  if (!stale && next.pending && typeof ev.preview === "string") {
    next.argsPreview = ev.preview;
    next.argsStream = undefined;
  }
  if (!stale && next.pending && typeof ev.tail === "string" && !next.argsPreview) next.argsStream = ev.tail;
  if (finished && (previous?.pending !== false || !stale)) {
    next.pending = false;
    next.content = typeof ev.content === "string" ? ev.content : "";
    next.failed = ev.failed === true || header?.status === "error";
  }
  return provisionalIndex < 0 ? [...blocks, next] : blocks.map((b, i) => i === provisionalIndex ? next : b);
}
