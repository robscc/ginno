import { describe, expect, it } from "vitest";
import type { ArtifactMeta } from "@/lib/types";
import { publishedFiles, verifiedEntry } from "./delivery";

const scope = "plan-book/item-one";
const ref = `/sessions/parent/collaboration/${scope}/attempt/files/chapter/one.md`;
const row = { path: "chapter/one.md", size: 20, sha256: "abc", artifact_id: "art", file_id: "file", ref };
const delivery = { attempt_id: "attempt", manifest_path: "manifest.json", files: [row] };
const meta: ArtifactMeta = {
  ok: true, exists: true,
  artifact: { id: "art", session_id: "parent", kind: "file", ref, created: 1, name: "one.md" },
  file: { id: "file", session_id: "parent", artifact_id: "art", path: ref, name: "one.md", kind: "text" },
};

describe("subagent delivery", () => {
  it("lists receipts for the current task and attempt only", () => {
    const done = { status: "done", delivery };
    expect(publishedFiles(done, "parent", scope)).toEqual([row]);
    expect(publishedFiles(done, "parent", "plan-book/item-two")).toEqual([]);
    expect(publishedFiles(done, "other", scope)).toEqual([]);
    expect(publishedFiles({ ...done, exchange_id: "retry" }, "parent", scope)).toEqual([]);
    const child = "standalone/child-abc";
    const file = { ...row, ref: ref.replace(scope, child) };
    expect(publishedFiles({ ...done, delivery: { ...delivery, files: [file] } }, "parent", child)).toEqual([file]);
  });
  it.each(["failed", "pending", "running", "stopped", "blocked"])("ignores stale delivery when %s", status => {
    expect(publishedFiles({ status, delivery }, "parent", scope)).toEqual([]);
  });
  it("does not treat declarations, missing IDs or child paths as publications", () => {
    const task = { status: "done", expected_outputs: [{ path: "one.md" }], result_summary: row.ref };
    expect(publishedFiles(task, "parent", scope)).toEqual([]);
    const files = [{ ...row, file_id: "" }, { ...row, artifact_id: "" }, { ...row, ref: "/child/one.md" }];
    expect(publishedFiles({ ...task, delivery: { ...delivery, files } }, "parent", scope)).toEqual([]);
  });
  it("requires a live matching parent artifact and registry entry", () => {
    expect(verifiedEntry(meta, "parent", row)).toBe(meta.file);
    for (const patch of [{ exists: false }, { ok: false }, { file: null }, { artifact: undefined },
      { artifact: { ...meta.artifact!, session_id: "child" } }, { artifact: { ...meta.artifact!, ref: "moved" } }]) {
      expect(verifiedEntry({ ...meta, ...patch }, "parent", row)).toBeUndefined();
    }
    for (const patch of [{ stale: true }, { id: "other" }, { session_id: "child" }, { artifact_id: null }, { path: "other" }]) {
      expect(verifiedEntry({ ...meta, file: { ...meta.file!, ...patch } }, "parent", row)).toBeUndefined();
    }
  });
});
