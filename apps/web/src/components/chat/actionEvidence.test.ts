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

describe("browser read receipts", () => {
  const snapshot = { mode: "delta", snapshot_id: "a".repeat(32), base: "b".repeat(32), full_bytes: 2048, sent_bytes: 121 };
  const event = { ...end, name: "browser_read_page", snapshot };
  it("binds compact metadata to the matching event only", () => {
    const pending = applyBlock([], { ...event, event: "tool.start" });
    expect(applyBlock(pending, { ...event, content: "" })).toMatchObject([{ snapshot, pending: false }]);
    for (const invalid of [undefined, { ...snapshot, sent_bytes: 2048 }, { ...snapshot, base: null }, { ...snapshot, full_bytes: 16385 }]) {
      expect(applyBlock([], { ...event, snapshot: invalid, content: JSON.stringify(snapshot) })[0]).not.toHaveProperty("snapshot");
    }
    expect(applyBlock([], { ...event, id: undefined })[0]).not.toHaveProperty("snapshot");
  });
  it("keeps pauses distinct from success and missing foreground samples", () => {
    const pause = { code: "REJECTED", dispatched: false, verified: null, reason: "PREPARE_TIMEOUT" };
    expect(receipt(pause)).toEqual({ code: pause.code, reason: pause.reason, foreground: undefined });
    expect(receipt({ ...evidence, reason: pause.reason })).not.toHaveProperty("reason");
  });
});
