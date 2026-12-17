import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it } from "vitest";
import messages from "../../../../messages/zh-CN/delegatedChat.json";
import english from "../../../../messages/en/delegatedChat.json";
import type { DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { DelegatedSessionState } from "./sessionState";
import { FollowupControls, reminderSeconds } from "./FollowupControls";

const snapshot: DelegatedSnapshot = {
  project_slug: "test", session_id: "session", id: "mandate", instance_id: "mock", binding_ref: "one",
  account_label: "Test", peer_label: "A", phase: "waiting", goal: "Time", scope: "Scheduling", mode: "review",
  revision: 2, events: [], profile: null, draft: null, question: null, summary: null,
};

function render(change: Partial<DelegatedSnapshot>, pending = false, en = false) {
  return renderToStaticMarkup(<NextIntlClientProvider locale={en ? "en" : "zh-CN"}
    messages={en ? english : messages} timeZone="UTC">
    <FollowupControls snapshot={{ ...snapshot, ...change }} client={new DelegatedSessionState(snapshot)} pending={pending} />
  </NextIntlClientProvider>);
}

it("accepts whole units only within the server's inclusive seconds range", () => {
  for (const value of ["", "0", "59", "60.0", "-60", "1e2", "2592001"]) expect(reminderSeconds(value, "seconds")).toBeNull();
  expect(reminderSeconds("1", "minutes")).toBe(60);
  expect(reminderSeconds("61", "seconds")).toBe(61);
  expect(reminderSeconds("720", "hours")).toBe(2592000);
  expect(reminderSeconds("31", "days")).toBeNull();
});

it("uses one shared reminder for multiple contacts and locks it while pending", () => {
  const html = render({ contacts: [snapshot, { ...snapshot, binding_ref: "two" }] }, true);
  expect(html).toContain("所有联系人共用一个提醒");
  expect(html).toContain("不会自动发送催办消息");
  expect(html.match(/开启提醒/g)).toHaveLength(1);
  expect(html).toContain("<fieldset disabled");
  expect(render({})).not.toContain("所有联系人");
});

it("allows rearming even after new activity clears the inbox highlight", () => {
  const followup = { remind_after: 3600, reminded_at: "2026-01-01T00:00:00Z", pending: false };
  expect(render({ followup })).toContain("再次设置");
  expect(render({ followup }, false, true)).toContain("1 hour");
  expect(render({ followup, phase: "finished" })).toBe("");
  expect(render({ followup, phase: "expired" })).toBe("");
});
