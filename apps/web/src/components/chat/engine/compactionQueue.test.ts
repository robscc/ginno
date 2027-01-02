import { describe, expect, it, vi } from "vitest";
import type { SteerItem } from "@/lib/steerQueue";
import type { EngineCtx } from "./ctx";
import { flushSteerQueue, recallSteers } from "./steer";

function fixture() {
  const entry: SteerItem = {
    steerId: "local-1", deferred: true, agentId: "dev", turnId: "", status: "queued",
    text: "Review @file", mentions: [{ kind: "artifact", id: "file", label: "file" }],
    images: [{name: "test.png", data: "png", mediaType: "image/png", preview: "preview"}],
    files: [{id: "f1", name: "test.md", path: "test.md", kind: "document"}],
  };
  const send = vi.fn();
  const attemptSend = vi.fn();
  const ctx = {
    compactionRef: { current: { a: {stage: "writing", startedAtMs: 20} } },
    curSessionIdRef: { current: "b" },
    draftCacheRef: { current: { a: { input: "Draft", attachments: [] }, b: { input: "Other" } } },
    mentionsRef: { current: {} },
    steerQ: { recall: vi.fn(() => [entry]), takeOldest: vi.fn(() => entry) },
    socketsRef: { current: { a: { send } } }, attemptSend,
  } as unknown as EngineCtx;
  return { ctx, entry, send, attemptSend };
}

describe("local messages during compaction", () => {
  it("defers the entire payload until the lock is released", () => {
    const { ctx, entry, attemptSend } = fixture();
    flushSteerQueue(ctx, "a");
    expect(ctx.steerQ.takeOldest).not.toHaveBeenCalled();
    ctx.compactionRef.current.a = null;
    flushSteerQueue(ctx, "a");
    expect(attemptSend).toHaveBeenCalledTimes(1);
    expect(attemptSend).toHaveBeenCalledWith("a", {
      text: entry.text, mentions: entry.mentions, agentId: "dev", files: entry.files, images: entry.images,
    });
  });

  it("recalls local entries without a server ack even after switching sessions", () => {
    const { ctx, entry, send } = fixture();
    recallSteers(ctx, "a");
    expect(send).not.toHaveBeenCalled();
    expect(ctx.draftCacheRef.current.a).toMatchObject({
      input: "Review @file\nDraft", attachments: entry.images, files: entry.files,
    });
    expect(ctx.mentionsRef.current.a).toEqual(entry.mentions);
    expect(ctx.draftCacheRef.current.b?.input).toBe("Other");
  });
});
