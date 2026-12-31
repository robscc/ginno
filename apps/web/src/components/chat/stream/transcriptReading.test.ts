import { expect, it } from "vitest";
import { foldReportRows } from "../blocks/reportFold";
import type { ChatMsg } from "../streamCore";
import { clearReadingAnchor, getReadingAnchor, saveReadingAnchor } from "@/lib/sessionReading";
import { transcriptRowKeys } from "@/lib/sessionFind";
import { readingMessageId, readingRowKey, transcriptRenderKeys, visibleSourceIndices } from "./transcriptReading";

const row = (id: string): ChatMsg => ({ id, role: "assistant", blocks: [{ kind: "text", text: id }] });
const hidden: ChatMsg[] = [
  { id: "report", role: "system", blocks: [{ kind: "subagent_result", sessionId: "child", summary: "ok" }] },
  { ...row("failed"), error: true },
  { id: "spawn", role: "system", blocks: [{ kind: "subagent_spawn", sessionId: "child", goal: "task" }] },
];
it.each(hidden)("preserves source index after hidden $id including the final row", (item) => {
  const rows = [row("host"), item, row("next"), row("tail")];
  const keys = rows.map((_, i) => `k${i}`);
  const indices = visibleSourceIndices(rows, foldReportRows(rows, { attention: () => null }));
  expect(indices).toEqual([0, 2, 3]);
  expect(indices.map(i => readingMessageId(rows, keys, keys[i]))).toEqual(["host", "next", "tail"]);
  expect(readingMessageId(rows, keys, "missing")).toBeUndefined();
});
it("hides context-only event rows like compacted-summary notices", () => {
  const ctx: ChatMsg = { id: "ctx", role: "system", blocks: [{ kind: "context", text: "Earlier conversation compacted" }] };
  const rows = [row("host"), ctx, row("tail")];
  expect(visibleSourceIndices(rows, foldReportRows(rows, { attention: () => null }))).toEqual([0, 2]);
});

it("restores a cold anchor by ID after paging changes keys and offsets", () => {
  const rows = [row("host"), ...hidden, row("tail")];
  const keys = rows.map((_, i) => `k${i}`);
  saveReadingAnchor("cold", { messageId: readingMessageId(rows, keys, "k4")!, offset: -83 });
  const anchor = getReadingAnchor("cold")!;
  expect(readingRowKey([], [], anchor.messageId)).toBeUndefined();
  const loaded = [row("older"), ...structuredClone(rows)];
  expect(readingRowKey(loaded, loaded.map((_, i) => `new${i}`), anchor.messageId)).toBe("new5");
  expect(anchor.offset).toBe(-83);
  clearReadingAnchor("cold");
});

const live: ChatMsg = { id: "live", role: "assistant", turnId: "turn", blocks: [] };
const saved: ChatMsg = { ...live, id: "saved", history: true };

it("keeps the same turn mounted while physical search and reading IDs change", () => {
  const before = transcriptRowKeys([live]);
  const after = transcriptRowKeys([saved]);
  const current = transcriptRenderKeys([live], before, "session");
  expect(current).toEqual(transcriptRenderKeys([saved], after, "session"));
  expect(before).not.toEqual(after);
  expect(current).not.toEqual(transcriptRenderKeys([saved], after, "other"));
  expect(current).not.toEqual(transcriptRenderKeys([{ ...saved, turnId: "new" }], after, "session"));
});

it("keeps physical identities for multiple replies, error cards, user rows and legacy messages", () => {
  const rows: ChatMsg[] = [live, saved, { ...live, role: "user" }, { ...live, turnId: "e", error: true },
    { ...live, turnId: undefined }];
  const ids = transcriptRowKeys(rows);
  expect(transcriptRenderKeys(rows, ids, "session")).toEqual(ids);
});
