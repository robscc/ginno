import { afterEach, expect, it, vi } from "vitest";
import type { ChatMsg } from "../streamCore";
import { needsResume, readingIndex } from "./readingProgress";

const answer: ChatMsg = { id: "saved", role: "assistant", turnId: "t1", blocks: [] };
const point = { messageId: "live", turnId: "t1", role: "assistant" as const, offset: 0 };

afterEach(() => { vi.unstubAllGlobals(); vi.resetModules(); });

it("matches an adopted reply only when its turn and role are unambiguous", () => {
  const rows: ChatMsg[] = [{ ...answer, id: "q", role: "user" }, answer];
  expect(readingIndex(rows, point)).toBe(1);
  rows.push({ ...answer, id: "second" });
  expect(readingIndex(rows, point)).toBe(-1);
  expect(readingIndex(rows, { ...point, messageId: "second" })).toBe(2);
  expect(readingIndex(rows, { ...point, turnId: undefined })).toBe(-1);
});

it("follows short additions but resumes at a long continuation or an older window", () => {
  expect(needsResume(120, 440, false)).toBe(false);
  expect(needsResume(441, 440, false)).toBe(false);
  expect(needsResume(460, 440, false)).toBe(true);
  expect(needsResume(120, 440, true)).toBe(true);
});

it("restores a block bookmark and separate reading progress across a new window, then purges both", async () => {
  const disk = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => disk.get(key),
    setItem: (key: string, value: string) => disk.set(key, value),
  });
  const first = await import("@/lib/sessionReading");
  const pos = { messageId: "earlier", block: 4, offset: -25, lastSeen: { ...point, block: 6, chars: 219 } };
  first.saveReadingAnchor("s", pos);
  first.persistReadingAnchor("s");
  vi.resetModules();
  const next = await import("@/lib/sessionReading");
  expect(next.getReadingAnchor("other")).toBeUndefined();
  expect(next.getReadingAnchor("s")).toMatchObject(pos);
  next.clearReadingAnchor("s");
  expect(next.getReadingAnchor("s")).toBeUndefined();
});
