import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearSubmittedDraft, composerDraftKey, readComposerDraft, writeComposerDraft } from "./composerDraft";
import { ownerSendRequestId } from "./ownerSendRequest";

const target = { project_slug: "project", session_id: "session", id: "m", instance_id: "a", binding_ref: "b" };
const key = (purpose: "guide" | "direct", id: string) => composerDraftKey({ ...target, id }, purpose);
const store = new Map<string, string>();

beforeEach(() => {
  store.clear();
  vi.stubGlobal("sessionStorage", {
    getItem: (name: string) => store.get(name) ?? null,
    setItem: (name: string, value: string) => store.set(name, value),
    removeItem: (name: string) => store.delete(name),
  });
});
afterEach(() => vi.unstubAllGlobals());

describe("listening window composer drafts", () => {
  it("partitions both purposes by project, session, mandate, sending account and recipient", () => {
    const guide = composerDraftKey(target, "guide");
    const direct = composerDraftKey(target, "direct");
    writeComposerDraft(guide, { text: "private" });
    expect(readComposerDraft(direct).text).toBe("");
    writeComposerDraft(direct, { text: "public" });
    expect(readComposerDraft(guide).text).toBe("private");
    for (const field of Object.keys(target)) {
      const other = { ...target, [field]: "different" };
      expect(readComposerDraft(composerDraftKey(other, "guide")).text).toBe("");
      expect(readComposerDraft(composerDraftKey(other, "direct")).text).toBe("");
    }
    expect(store.get(direct)).not.toContain("private");
    expect(store.get(guide)).not.toContain("public");
  });

  it("does not erase newer edits or the opposite draft when a late response arrives", () => {
    const direct = key("direct", "inflight");
    const guide = key("guide", "inflight");
    const submitted = { text: "message" };
    writeComposerDraft(direct, submitted);
    writeComposerDraft(guide, { text: "keep this note" });
    writeComposerDraft(direct, { text: "new message" });
    clearSubmittedDraft(direct, submitted);
    expect(readComposerDraft(direct).text).toBe("new message");
    clearSubmittedDraft(guide, readComposerDraft(guide));
    expect(readComposerDraft(guide).text).toBe("");
    expect(store.has(guide)).toBe(false);
    expect(readComposerDraft(direct).text).toBe("new message");
    clearSubmittedDraft(direct, readComposerDraft(direct));
    expect(store.size).toBe(0);
  });

  it("restores a pending direct attempt after reload without giving retries a new request id", async () => {
    const direct = key("direct", "retry");
    const attempt = { command: "owner_send", text: "message", id: "first" };
    writeComposerDraft(direct, { text: " message ", attempt });
    vi.resetModules();
    const fresh = await import("./composerDraft");
    const restored = fresh.readComposerDraft(direct);
    expect(restored.text).toBe(" message ");
    expect(ownerSendRequestId("owner_send", restored.text.trim(), restored.attempt ?? null)).toBe("first");
    expect(fresh.readComposerDraft(key("guide", "retry")).text).toBe("");
  });

  it("falls back to separate in-memory drafts when storage is unavailable or malformed", () => {
    const guide = key("guide", "blocked");
    const direct = key("direct", "blocked");
    store.set(direct, "{broken");
    expect(readComposerDraft(direct).text).toBe("");
    vi.stubGlobal("sessionStorage", undefined);
    writeComposerDraft(guide, { text: "private" });
    expect(readComposerDraft(direct).text).toBe("");
    writeComposerDraft(direct, { text: "outgoing" });
    expect(readComposerDraft(guide).text).toBe("private");
    expect(readComposerDraft(direct).text).toBe("outgoing");
  });
});
