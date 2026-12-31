import { expect, it } from "vitest";
import type { ChatMsg } from "../streamCore";
import { isContextOnlyRow } from "./contextRows";

const row = (id: string, role: ChatMsg["role"], blocks: ChatMsg["blocks"]): ChatMsg => ({ id, role, blocks });

it("hides system rows made only of context announcements", () => {
  expect(isContextOnlyRow(row("s", "system", [
    { kind: "context", text: "Earlier conversation compacted into a summary" },
  ]))).toBe(true);
});

it("keeps actionable, report, mixed and non-system rows in the transcript", () => {
  const context = { kind: "context" as const, text: "ctx" };
  const task = { kind: "task_event" as const, taskId: "t", ev: "finished" };
  expect(isContextOnlyRow(row("s", "system", [task]))).toBe(false);
  expect(isContextOnlyRow(row("s", "system", [context, task]))).toBe(false);
  expect(isContextOnlyRow(row("a", "assistant", [context]))).toBe(false);
  expect(isContextOnlyRow(row("empty", "system", []))).toBe(false);
});
