import { afterEach, describe, expect, it, vi } from "vitest";
import { clearDismissal, readDismissal, recapVersion, saveDismissal } from "./recapDismissal";

const recap = {
  summary: "private summary", next_steps: ["private task"], trigger: "manual" as const,
  generated_at: 17, content_hash: "one", last_turn_id: "a", model: "chat/model",
};

afterEach(() => { vi.unstubAllGlobals(); });

describe("recap dismissal", () => {
  it("persists a per-session version with no conversation text", () => {
    const data = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => data.get(key) ?? null,
      setItem: (key: string, value: string) => data.set(key, value),
      removeItem: (key: string) => data.delete(key),
    });
    const version = recapVersion(recap);
    saveDismissal("one", version);
    expect(readDismissal("one")).toBe(version);
    expect(readDismissal("two")).toBeNull();
    expect(JSON.stringify([...data])).not.toContain("private");
    expect(recapVersion({ ...recap, trigger: "auto" })).toBe(version);
    for (const change of [{ model: "chat/other" }, { generated_at: 18 }, { content_hash: "two" }]) {
      expect(recapVersion({ ...recap, ...change })).not.toBe(version);
    }
    clearDismissal("one");
    expect(data.size).toBe(0);
  });
  it("retains the dismissal in memory when storage is blocked", () => {
    vi.stubGlobal("localStorage", undefined);
    saveDismissal("blocked", recapVersion(recap));
    expect(readDismissal("blocked")).toBe(recapVersion(recap));
    clearDismissal("blocked");
    expect(readDismissal("blocked")).toBeNull();
  });
});
