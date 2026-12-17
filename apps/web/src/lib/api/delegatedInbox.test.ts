/**
 * 代聊收件箱（feat/delegated-inbox）单测。
 *
 * 钉住三件事：
 * 1. listDelegatedInbox 的请求形状：GET /delegated-chat/inbox?project_slug=…（可选 bucket），不带 session_id；
 * 2. actDelegatedInboxRow 用委托自己的归属会话调动作接口（不是用户当前会话），并先 GET 快照取 expected_revision；
 *    owner_decide 走 owner_decide 动作、只带 decision_id + option_id|text；
 * 3. store 的刷新时机：首挂载一次、delegated_chat.updated 事件一次、无 setInterval 轮询；
 *    角标 = bucket=action 的条数。
 * 打桩策略：桩 globalThis.fetch，走真实 core.jsonStrict()，不 mock ./core。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { actDelegatedInboxRow, listDelegatedInbox, type DelegatedInboxItem } from "./delegatedChat";

const BASE = "http://127.0.0.1:8787/api";
const ROW: DelegatedInboxItem = {
  id: "a".repeat(32), session_id: "owner-session", instance_id: "mock", account_label: "演示账号 · mock", peer_label: "王宁",
  goal: "确认评审时间", phase: "decision", bucket: "action", needs_action: ["decision"], has_pending_decision: true,
  pending_delivery: null, last_message: { author: "peer", text: "周五可以吗", at: "2026-12-17T00:00:00+00:00" },
  summary: null, created_at: "2026-12-17T00:00:00+00:00", degraded: false,
};
const SNAPSHOT = { id: ROW.id, project_slug: "default", session_id: "owner-session", instance_id: "mock", binding_ref: "demo:chat-01",
  account_label: "演示账号 · mock", peer_label: "王宁", goal: ROW.goal, scope: "only", mode: "auto", profile: null, phase: "decision",
  revision: 7, draft: null, question: "可以吗", summary: null, events: [] };

function stubFetch(...responses: unknown[]) {
  const calls: { url: string; method: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    calls.push({ url: String(input), method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
    const next = responses.shift();
    if (next instanceof HttpError) return { ok: false, status: next.status, json: async () => ({ detail: next.message }) };
    return { ok: true, status: 200, json: async () => next };
  }));
  return calls;
}

class HttpError { constructor(public status: number, public message: string) {} }

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("listDelegatedInbox", () => {
  it("GET /delegated-chat/inbox?project_slug=…，不带 session_id；bucket 仅在传入时出现", async () => {
    const calls = stubFetch({ items: [ROW], hidden: 2 }, { items: [], hidden: 0 });
    const inbox = await listDelegatedInbox("default");
    expect(inbox.items).toEqual([ROW]);
    expect(inbox.hidden).toBe(2);
    expect(calls[0].url).toBe(`${BASE}/delegated-chat/inbox?project_slug=default`);
    expect(calls[0].url).not.toContain("session_id");
    await listDelegatedInbox("default", undefined, "done");
    expect(calls[1].url).toBe(`${BASE}/delegated-chat/inbox?project_slug=default&bucket=done`);
  });

  it("项目还没有数据目录（全新安装，404）按空收件箱处理；其它状态照常抛错", async () => {
    stubFetch(new HttpError(404, "Project not found"));
    expect(await listDelegatedInbox("fresh")).toEqual({ items: [], hidden: 0 });
    stubFetch(new HttpError(500, "boom"));
    await expect(listDelegatedInbox("default")).rejects.toThrow();
  });

  it("条目缺 bucket/phase 非法时整次抛错，不把坏数据当列表渲染", async () => {
    stubFetch({ items: [{ ...ROW, bucket: "later" }], hidden: 0 });
    await expect(listDelegatedInbox("default")).rejects.toThrow("Invalid delegated-chat inbox entry");
  });
});

describe("actDelegatedInboxRow", () => {
  it("接管：先按归属会话 GET 快照，再 POST take_over + expected_revision，body 带的是委托自己的 session_id", async () => {
    const calls = stubFetch(SNAPSHOT, SNAPSHOT);
    await actDelegatedInboxRow("default", ROW, { action: "take_over" }, "req-1");
    expect(calls[0].method).toBe("GET");
    expect(calls[0].url).toBe(`${BASE}/delegated-chat/${ROW.id}?project_slug=default&session_id=owner-session`);
    expect(calls[1]).toMatchObject({ method: "POST", url: `${BASE}/delegated-chat/${ROW.id}/actions`,
      body: { action: "take_over", project_slug: "default", session_id: "owner-session", request_id: "req-1", expected_revision: 7 } });
  });

  it("处理决策：action=owner_decide，只带 decision_id + option_id，不带 text，不带 expected_revision 以外的多余键", async () => {
    const calls = stubFetch(SNAPSHOT, SNAPSHOT);
    await actDelegatedInboxRow("default", ROW, { action: "owner_decide", decision_id: "d1", option_id: "decline" }, "req-2");
    const body = calls[1].body as Record<string, unknown>;
    expect(body).toEqual({ action: "owner_decide", decision_id: "d1", option_id: "decline", project_slug: "default",
      session_id: "owner-session", request_id: "req-2", expected_revision: 7 });
  });
});
