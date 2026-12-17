import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import enMessages from "../../../../messages/en/delegatedChat.json";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import {
  clearCreateDraft, createDraftKey, emptyDraft, isEmptyDraft, modeBoundary, preparedMandateId, readCreateDraft, writeCreateDraft,
} from "./createDraft";
import { DelegatedSessionState } from "./sessionState";
import { DelegatedPrepareCard } from "./DelegatedPrepareCard";
import { ModeBoundary } from "./CreateForm";

const host = { project_slug: "p", session_id: "s-one" };
const other = { project_slug: "p", session_id: "s-two" };

class MemoryStorage {
  map = new Map<string, string>();
  getItem(key: string) { return this.map.get(key) ?? null; }
  setItem(key: string, value: string) { this.map.set(key, value); }
  removeItem(key: string) { this.map.delete(key); }
}

let storage: MemoryStorage;
beforeEach(() => { storage = new MemoryStorage(); vi.stubGlobal("localStorage", storage); });
afterEach(() => vi.unstubAllGlobals());

describe("create draft persistence", () => {
  it("keeps drafts per session and restores every field, mode and the more-settings state", () => {
    const draft = { ...emptyDraft(), selected: '["mock","chat-01"]', goal: "约评审", scope: "只问时间", deadline: "2027-01-01T10:00",
      resources: ["/a.txt"], path: "", mode: "auto" as const, enableFeedback: true, feedback: { report: "decisions" as const, adjust_plan: true, calendar_read: false },
      profile: { name: "简短直接", traits: "t", samples: "s" }, moreOpen: true, savedAt: 0 };
    writeCreateDraft(host, draft, storage);
    const restored = readCreateDraft(host, storage);
    expect(restored).toMatchObject({ selected: draft.selected, goal: "约评审", scope: "只问时间", deadline: "2027-01-01T10:00",
      resources: ["/a.txt"], mode: "auto", enableFeedback: true, feedback: { report: "decisions", adjust_plan: true }, moreOpen: true,
      profile: { name: "简短直接" } });
    // 另一个会话独立
    expect(readCreateDraft(other, storage)).toEqual(emptyDraft());
    expect(storage.getItem(createDraftKey(other))).toBeNull();
    expect(storage.getItem(createDraftKey(host))).not.toBeNull();
  });

  it("clears the draft after a successful submit and drops empty drafts automatically", () => {
    clearCreateDraft(host, storage);
    expect(readCreateDraft(host, storage)).toEqual(emptyDraft());
    writeCreateDraft(host, emptyDraft(), storage);
    expect(storage.getItem(createDraftKey(host))).toBeNull();
    expect(isEmptyDraft({ ...emptyDraft(), mode: "auto" })).toBe(false);
  });

  it("does not restore grants from a v1 draft whose original recipient cannot be verified", () => {
    storage.setItem(createDraftKey(host), JSON.stringify({
      ...emptyDraft(), version: 1, selected: '["acct","new-contact"]', savedAt: Date.now(),
      goal: "old goal", scope: "old scope", resources: ["old-file"], path: "pending", mode: "auto",
      deadline: "2035-01-01T12:00", profile: { name: "old voice" }, enableFeedback: true,
      feedback: { report: "all", adjust_plan: true, calendar_read: true },
    }));
    expect(readCreateDraft(host)).toEqual(emptyDraft());
  });

  it("ignores corrupted or foreign-version drafts", () => {
    storage.setItem(createDraftKey(host), "{not json");
    expect(readCreateDraft(host, storage)).toEqual(emptyDraft());
    storage.setItem(createDraftKey(host), JSON.stringify({ ...emptyDraft(), version: 3, goal: "unsupported", savedAt: Date.now() }));
    expect(readCreateDraft(host, storage)).toEqual(emptyDraft());
    storage.setItem(createDraftKey(host), JSON.stringify({ ...emptyDraft(), mode: "bogus", resources: "x" }));
    expect(readCreateDraft(host, storage)).toMatchObject({ mode: "review", resources: [] });
  });

  it("falls back to the global localStorage when no storage is passed", () => {
    writeCreateDraft(host, { ...emptyDraft(), goal: "g" });
    expect(JSON.parse(storage.getItem(createDraftKey(host))!)).toMatchObject({ goal: "g", version: 2 });
  });
});

describe("mode boundary copy", () => {
  it("builds the boundary line from the current scope and falls back when the scope is empty", () => {
    expect(modeBoundary("auto", "周五 14:00–17:00 的安排")).toEqual({ key: "boundaryAuto", values: { scope: "周五 14:00–17:00 的安排" } });
    expect(modeBoundary("review", " 只问时间 ")).toEqual({ key: "boundaryReview", values: { scope: "只问时间" } });
    expect(modeBoundary("full_auto", "x")).toEqual({ key: "boundaryFullAuto", values: { scope: "x" } });
    expect(modeBoundary("auto", "   ")).toEqual({ key: "boundaryEmpty", values: {} });
  });

  it("renders the concrete sentence next to the mode selector and the empty-scope fallback", () => {
    const html = renderBoundary("auto", "周五 14:00–17:00 的安排");
    expect(html).toContain("Ginno 可以直接确认 周五 14:00–17:00 的安排。其他事情需要先征得你的同意。");
    expect(renderBoundary("auto", "")).toContain("按「帮我跟进」模式，Ginno 会先问我再继续。");
    expect(renderBoundary("review", "只问时间")).toContain("每条消息都先给我看。范围：「只问时间」。");
  });
});

function renderBoundary(mode: "review" | "auto" | "full_auto", scope: string) {
  return renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
    <ModeBoundary id="x" mode={mode} scope={scope} />
  </NextIntlClientProvider>);
}

describe("prepared mandate id", () => {
  it("extracts the mandate id from prepare_delegated_chat's success result only", () => {
    expect(preparedMandateId("代聊委托 abc123 已准备，联系人为「王宁」。请引导用户…")).toBe("abc123");
    expect(preparedMandateId("没有匹配的已核验单聊。")).toBeUndefined();
    expect(preparedMandateId(JSON.stringify({ ok: false, message: "已保留旧委托。" }))).toBeUndefined();
    expect(preparedMandateId(undefined)).toBeUndefined();
  });
});

const snap = (overrides: Partial<DelegatedSnapshot> = {}): DelegatedSnapshot => ({
  ...host, id: "m1", instance_id: "mock", binding_ref: "chat-01", peer_label: "王宁", account_label: "演示账号",
  goal: "约评审", scope: "周五 14:00–17:00 的安排", mode: "review", profile: null, phase: "ready", revision: 2, summary: null, question: null, events: [],
  draft: { id: "first", revision: 2, text: "周五下午 4 点评审，你方便吗？", approved: false, evidence: [], reason: "reply" }, ...overrides,
});

describe("DelegatedPrepareCard", () => {
  it("shows the four items, both bottom dropdowns and the two actions without the panel", () => {
    const html = renderToStaticMarkup(<NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="Asia/Shanghai">
      <DelegatedPrepareCard snapshot={snap()} client={new DelegatedSessionState(host)} pending={false} onOpen={vi.fn()} />
    </NextIntlClientProvider>);
    for (const text of ["和谁聊", "聊什么", "哪些事可以替我决定", "第一条准备发", "王宁", "约评审", "周五 14:00–17:00 的安排",
      "周五下午 4 点评审，你方便吗？", "发送方式", "口吻", "修改", "确认发送并代聊", "更多设置"]) expect(html).toContain(text);
    expect(html).toContain('data-testid="prepare-start"');
    expect(html).toContain('data-mode-boundary="boundaryReview"');
  });

  it("uses the exact English labels and the recommended marker in en", () => {
    const html = renderToStaticMarkup(<NextIntlClientProvider locale="en" messages={enMessages} timeZone="Asia/Shanghai">
      <DelegatedPrepareCard snapshot={snap({ mode: "auto" })} client={new DelegatedSessionState(host)} pending={false} onOpen={vi.fn()} />
    </NextIntlClientProvider>);
    expect(html).toContain("Quick handoff · chat with 王宁");
    expect(html).toContain("Ginno may confirm 周五 14:00–17:00 的安排 directly. Anything else needs your approval first.");
    expect(html).toContain("Send and delegate");
  });
});
