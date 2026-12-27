import { describe, expect, it } from "vitest";
import type { ChatMsg } from "../streamCore";
import { appTurn, type AppTurnProps } from "./appTurn";

function project(blocks: ChatMsg["blocks"], overrides: Partial<AppTurnProps> = {}) {
  return appTurn({ rows: [{ id: "row", role: "assistant", turnId: "t", blocks }],
    turnId: "t", liveId: "row", parked: false, offline: false, ...overrides });
}

describe("current app turn", () => {
  it("shows only tool names and public response text", () => {
    const blocks: ChatMsg["blocks"] = [{ kind: "thinking", text: "internal" }];
    expect(project(blocks)).toEqual({ phase: "working" });
    blocks.push({ kind: "tool", id: "m", name: "move_task", pending: true, content: "private", argsPreview: "secret" });
    expect(project(blocks)).toEqual({ phase: "tool", step: "m", text: "move_task" });
    blocks.push({ kind: "text", text: "Result<ginno_citations>secret" });
    expect(project(blocks, { liveId: null })).toEqual({ phase: "reply", text: "Result" });
  });
  it("keeps one stable step across text deltas, then replaces it", () => {
    const blocks: ChatMsg["blocks"] = [{ kind: "text", text: "one" }];
    const step = project(blocks)?.step;
    blocks[0] = { kind: "text", text: "one two" };
    expect(project(blocks)).toEqual({ phase: "streaming", text: "one two", step });
    blocks.push({ kind: "tool", name: "read", content: "private", pending: false });
    expect(project(blocks)).toEqual({ phase: "working" });
    expect(project(blocks, { parked: true })).toEqual({ phase: "waiting" });
    expect(project(blocks, { offline: true })).toEqual({ phase: "offline" });
  });
  it("keeps the same assistant bubble across a resumed turn id", () => {
    const answer: ChatMsg = { id: "row", role: "assistant", turnId: "resumed", blocks: [{ kind: "text", text: "OK" }] };
    expect(project([], { rows: [answer], replyId: "row", liveId: null })).toEqual({ phase: "reply", text: "OK" });
  });
  it("does not borrow an unrelated turn or claim an interrupted answer completed", () => {
    const reply: ChatMsg = { id: "row", role: "assistant", turnId: "t", blocks: [{ kind: "text", text: "partial" }] };
    expect(project([], { turnId: "other" })).toBeNull();
    expect(project([], { rows: [{ ...reply, stopped: true }], liveId: null })?.phase).toBe("stopped");
    expect(project([], { rows: [{ ...reply, failed: true }], liveId: null })?.phase).toBe("failed");
    expect(project([], { rows: [{ ...reply, role: "user", status: "failed" }] })?.phase).toBe("failed");
  });
});
