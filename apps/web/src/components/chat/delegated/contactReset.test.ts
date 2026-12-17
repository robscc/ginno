import { describe, expect, it } from "vitest";
import { bindingKey, emptyDraft, readCreateDraft, selectRecipient, writeCreateDraft, type CreateDraft } from "./createDraft";

const host = { project_slug: "demo", session_id: "one" };
const first = bindingKey({ instance_id: "mock", binding_ref: "chat:1" });
const original: CreateDraft = {
  ...emptyDraft(), selected: first, goal: "甲目标", scope: "甲授权", mode: "full_auto",
  deadline: "2030-04-01T12:00", resources: ["a.txt", "b.txt"], path: "pending.txt",
  enableFeedback: true, feedback: { report: "decisions", calendar_read: true, adjust_plan: true },
  profile: { name: "甲", traits: "私密", samples: "样例", message_count: 3 }, moreOpen: true,
};

function restore(draft: CreateDraft) {
  const values = new Map<string, string>();
  writeCreateDraft(host, draft, {
    setItem: (key, value) => values.set(key, value), removeItem: (key) => values.delete(key),
  });
  return readCreateDraft(host, { getItem: (key) => values.get(key) ?? null });
}

describe("代聊创建授权按账号和绑定隔离", () => {
  it("核验同一绑定保留完整草稿", () => {
    const restored = restore(original);
    expect(restored).toEqual({ ...original, savedAt: expect.any(Number) });
    expect(selectRecipient(restored, first)).toBe(restored);
  });

  it.each([
    bindingKey({ instance_id: "mock", binding_ref: "chat:2" }),
    bindingKey({ instance_id: "other", binding_ref: "chat:1" }),
    "",
  ])("切换至 %s 后重载再切回也不恢复旧授权", (selected) => {
    const next = selectRecipient(original, selected);
    expect(next).toEqual({ ...emptyDraft(), selected, moreOpen: true });
    const restored = restore(next);
    expect(restored.selected).toBe(selected);
    expect(selectRecipient(restored, first)).toEqual({ ...emptyDraft(), selected: first, moreOpen: restored.moreOpen });
  });
});
