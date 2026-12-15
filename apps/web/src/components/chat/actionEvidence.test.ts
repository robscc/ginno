import { describe, expect, it } from "vitest";
import { applyBlock } from "./streamCore";
import { receipt } from "./actionEvidence";
import { applyCodeModeFrame } from "./codeModeStream";

const evidence = { code: "VERIFIED", dispatched: true, verified: true };
const end = { event: "tool.end", id: "a", name: "write_file", content: JSON.stringify(evidence) };

describe("action receipts", () => {
  it("does not infer success from output, malformed triples or unpaired names", () => {
    expect(applyBlock([], end)[0]).not.toHaveProperty("evidence");
    expect(applyBlock([], { ...end, evidence, id: undefined })[0]).not.toHaveProperty("evidence");
    for (const raw of [{ ...evidence, dispatched: 1 }, { ...evidence, verified: null }, { ...evidence, code: "toString" }, { code: "TIMEOUT" }]) {
      expect(receipt(raw)).toBeUndefined();
    }
  });
  it("uses call ids and keeps empty receipts and negative foreground samples", () => {
    const pending = applyBlock([], { ...end, event: "tool.start" });
    const proof = { code: "TIMEOUT", dispatched: null, verified: null, foregroundChanged: false };
    const blocks = applyBlock(pending, { ...end, content: "", evidence: proof });
    expect(blocks).toMatchObject([{ id: "a", pending: false, evidence: proof }]);
    expect(receipt(proof)).toEqual({ code: "TIMEOUT", foreground: false });
    expect(applyBlock(blocks, { ...end, id: "b", evidence })).toMatchObject([{ evidence: proof }, { evidence }]);
  });
  it("preserves live Code Mode child evidence", () => {
    const frame = { event: "repl.inner.end", parentToolCallId: "p", innerCallId: "c", runId: "r", sequence: 1, name: "edit_file", evidence };
    expect(applyCodeModeFrame([], frame)).toMatchObject([{ codeModeSteps: [{ evidence }] }]);
  });
});
