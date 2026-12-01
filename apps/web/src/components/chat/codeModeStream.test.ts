import { describe, expect, it } from "vitest";
import type { Block, CodeModeStep } from "./blocks/types";
import { mergeCodeModeSteps } from "./codeModeStream";
import { applyBlock } from "./streamCore";

const outer = { id: "call-1", runId: "run-1", executionMode: "code_mode" };

function child(sequence: number, event: "start" | "update" | "end", runRevision: number) {
  return {
    event: `repl.inner.${event}`, runId: "run-1", parentToolCallId: "call-1",
    innerCallId: `run-1/${sequence}`, sequence, runRevision,
    name: sequence === 3 ? "bash" : "read_file",
    status: event === "end" ? "ok" : event === "update" ? "waiting_approval" : "requested",
    ...(event === "end" && { outputPreview: `result-${sequence}` }),
  };
}

function tools(blocks: Block[]) {
  return blocks.filter(b => b.kind === "tool");
}

describe("Code Mode tool frames", () => {
  it("upserts one parent and three steps despite replay, missing start and out-of-order revisions", () => {
    const frames = [
      { event: "tool.start", name: "repl", id: "call-1", requestId: "request-a" },
      child(2, "end", 8), child(3, "end", 10), child(1, "end", 5), child(2, "start", 6),
      { event: "tool.end", ...outer, innerCount: 3, runRevision: 11, content: '{"verified":true}' },
      child(2, "update", 7), child(3, "end", 10), { event: "tool.start", ...outer, runRevision: 1 },
      { event: "tool.start", name: "repl", id: "call-1", requestId: "request-a" },
    ];
    const [parent] = tools(frames.reduce(applyBlock, []));
    expect(tools(frames.reduce(applyBlock, []))).toHaveLength(1);
    expect(parent).toMatchObject({
      id: "call-1", executionMode: "code_mode", pending: false, content: '{"verified":true}',
      codeMode: { runId: "run-1", revision: 11, innerCount: 3 }, codeModeGapRevision: 10,
    });
    expect(mergeCodeModeSteps([], -1, parent.codeModeSteps ?? []).map(step => [step.innerCallId, step.status, step.outputPreview])).toEqual([
      ["run-1/1", "ok", "result-1"], ["run-1/2", "ok", "result-2"], ["run-1/3", "ok", "result-3"],
    ]);
  });

  it("isolates same-name native and ordinary tools and two distinct runs sharing a provider call ID", () => {
    const blocks = [
      { event: "tool.end", ...outer, runRevision: 3, innerCount: 0, content: "42" },
      { event: "tool.start", id: "vendor", name: "repl" },
      { event: "tool.end", id: "vendor", name: "repl", content: "ordinary" },
      { event: "tool.end", ...outer, runId: "run-2", runRevision: 4, failed: true, content: "error" },
    ].reduce(applyBlock, []);
    expect(tools(blocks)).toMatchObject([
      { id: "call-1", codeMode: { runId: "run-1", innerCount: 0 }, content: "42", pending: false },
      { id: "vendor", content: "ordinary", pending: false },
      { id: "call-1", codeMode: { runId: "run-2" }, failed: true, content: "error", pending: false },
    ]);
    expect(tools(blocks)[1].executionMode).toBeUndefined();
  });

  it("adopts a lightweight history parent without recreating it when the socket resumes", () => {
    const history: Block[] = [{
      kind: "tool", name: "repl", id: "call-1", pending: true, content: "", executionMode: "code_mode",
      codeMode: { runId: "run-1", revision: 7, innerCount: 2, detailAvailable: true },
    }];
    const steps = [child(2, "end", 9), child(2, "start", 6), child(1, "end", 5)];
    const live = tools(steps.reduce(applyBlock, history));
    expect(live).toHaveLength(1);
    expect(live[0].codeMode).toMatchObject({ revision: 9, innerCount: 2 });
    const saved: CodeModeStep[] = [
      { innerCallId: "run-1/1", sequence: 1, name: "read_file", status: "ok", outputPreview: "saved-1" },
      { innerCallId: "run-1/2", sequence: 2, name: "read_file", status: "waiting_approval" },
    ];
    expect(mergeCodeModeSteps(saved, 7, live[0].codeModeSteps ?? [])).toMatchObject([
      { sequence: 1, status: "ok", outputPreview: "saved-1" },
      { sequence: 2, status: "ok", outputPreview: "result-2" },
    ]);
  });
});


it("retains the zero-call calculation label only for the matching terminal run", () => {
  const initial = applyBlock([], {
    event: "tool.end", id: "cell", executionMode: "code_mode", content: "42",
    codeMode: { runId: "run-a", revision: 4, innerCount: 0, detailAvailable: true, purePython: true },
  });
  expect(initial[0]).toMatchObject({ pending: false, codeMode: { purePython: true } });
  const older = applyBlock(initial, {
    event: "tool.args", id: "cell", executionMode: "code_mode",
    codeMode: { runId: "run-a", revision: 3, innerCount: 0, detailAvailable: true },
  });
  expect(older[0]).toMatchObject({ pending: false, codeMode: { purePython: true } });
  const delegated = applyBlock(older, {
    event: "tool.end", id: "other-cell", executionMode: "code_mode", content: "42",
    codeMode: { runId: "run-b", revision: 4, innerCount: 0, detailAvailable: true },
  });
  expect(delegated[1]).toMatchObject({ pending: false, codeMode: { innerCount: 0 } });
  expect(delegated[1]).not.toMatchObject({ codeMode: { purePython: true } });
});
