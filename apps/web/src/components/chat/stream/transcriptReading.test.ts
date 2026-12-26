import { expect, it } from "vitest";
import { foldReportRows } from "../blocks/reportFold";
import type { ChatMsg } from "../streamCore";
import { clearReadingAnchor, getReadingAnchor, saveReadingAnchor } from "@/lib/sessionReading";
import { readingMessageId, readingRowKey, visibleSourceIndices } from "./transcriptReading";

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
