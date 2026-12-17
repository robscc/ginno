import { afterEach, describe, expect, it, vi } from "vitest";
import {
  authorizeDelegatedContacts, bindDelegatedContact, discoverDelegatedContacts, getDelegatedBindings, getDelegatedChat, trialDelegatedChat,
  type DelegatedEvent, type DelegatedSnapshot,
} from "@/lib/api/delegatedChat";
import { dispatchDelegatedUpdate, subscribeDelegatedUpdates } from "./delegatedEvents";
import { delegatedAttention, DelegatedSessionState, exactDraftAction, pendingDeliveries } from "./sessionState";
import { projectDelegatedTimeline } from "./timeline";

const host = { project_slug: "project / 中文", session_id: "session?one" };
const other = { project_slug: "other", session_id: "session-two" };
const binding = { instance_id: "shim", binding_ref: "opaque/chat", account_label: "Work", peer_label: "Lee" };
const profile = { name: "短句", traits: "少用形容词", samples: "收到。\n明天交付。" };
const input = { ...binding, goal: "Ask the time", scope: "Scheduling only", resources: ["/project/spec.md"],
  expires_at: "2027-01-01T10:00:00.000Z", mode: "review" as const, profile };
const body = "  原样发送\n第二行  ";

function snap(overrides: Partial<DelegatedSnapshot> = {}): DelegatedSnapshot {
  return { ...host, ...input, id: "mandate/one", phase: "ready", revision: 2, summary: null, question: null, events: [],
    draft: { id: "first", revision: 2, text: body, approved: false, evidence: [], reason: "reply" }, ...overrides };
}

function fetchMock() {
  const fetch = vi.fn<typeof globalThis.fetch>();
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

afterEach(() => vi.unstubAllGlobals());

describe("delegated chat session and checked commands", () => {
  it("creates a bound candidate, explicitly starts with the exact displayed draft, and only GETs on replay", async () => {
    const fetch = fetchMock();
    const start = deferred<Response>();
    const ready = snap();
    const sent = snap({ phase: "waiting", revision: 3, draft: null, events: [{ seq: 1, kind: "outgoing", text: body }] });
    fetch.mockResolvedValueOnce(json(ready)).mockReturnValueOnce(start.promise).mockResolvedValueOnce(json({ mandates: [sent] }));
    const requestId = vi.fn().mockReturnValueOnce("create-1").mockReturnValueOnce("start-1");
    const client = new DelegatedSessionState(host, undefined, requestId);
    const { instance_id, binding_ref, goal, scope, mode, resources, profile, expires_at } = input;
    const create = { instance_id, binding_ref, goal, scope, mode, resources, profile, expires_at };
    await client.create(create);
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, init] = fetch.mock.calls[0];
    expect(new URL(String(url)).pathname).toBe("/api/delegated-chat");
    expect(JSON.parse(String(init?.body))).toEqual({ ...host, ...create, request_id: "create-1" });

    const command = exactDraftAction("start", ready)!;
    expect(client.act(ready, { action: "start", draft_id: "first", text: body.trim() })).toBeUndefined();
    const operation = client.act(ready, command);
    expect(client.act(ready, command)).toBeUndefined();
    expect(fetch).toHaveBeenCalledTimes(2);
    const [actionUrl, actionInit] = fetch.mock.calls[1];
    expect(new URL(String(actionUrl)).pathname).toBe("/api/delegated-chat/mandate%2Fone/actions");
    expect(JSON.parse(String(actionInit?.body))).toEqual({ ...host, request_id: "start-1", expected_revision: 2,
      action: "start", draft_id: "first", text: body });
    start.resolve(json(sent));
    await operation;

    const reopened = new DelegatedSessionState(host, undefined, requestId);
    await reopened.refresh();
    expect(reopened.get().mandates).toEqual([sent]);
    expect(reopened.get().invalidated.size).toBe(0);
    expect(exactDraftAction("start", sent)).toBeUndefined();
    expect(fetch.mock.calls[2][1]?.method).toBeUndefined();
    expect(Object.fromEntries(new URL(String(fetch.mock.calls[2][0])).searchParams)).toEqual(host);
    expect(requestId).toHaveBeenCalledTimes(2);
  });

  it("reloads the scoped mandate after a 409 and rejects an old approval and a late list response", async () => {
    const fetch = fetchMock();
    const old = snap({ phase: "review" });
    const latest = snap({ phase: "review", revision: 3, events: [{ seq: 1, kind: "draft_revoked", text: "revoked", draft_id: "first" }], draft: { ...old.draft!, id: "new", revision: 3, text: "new wording" } });
    const late = deferred<Response>();
    fetch.mockResolvedValueOnce(json({ mandates: [old] })).mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(json({ detail: "stale authorization" }, 409)).mockResolvedValueOnce(json(latest));
    const requestId = vi.fn(() => "approve-1");
    const client = new DelegatedSessionState(host, undefined, requestId);
    await client.refresh();
    const loading = client.refresh();
    await client.act(old, exactDraftAction("approve", old)!);
    late.resolve(json({ mandates: [old] }));
    await loading;
    expect(client.get().error?.conflict).toBe(true);
    expect(client.get().mandates).toEqual([latest]);
    expect(client.get().invalidated.has(latest.id)).toBe(true);
    expect(client.act(old, exactDraftAction("approve", old)!)).toBeUndefined();
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(requestId).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(fetch.mock.calls[2][1]?.body))).toMatchObject({ ...host, expected_revision: 2, draft_id: "first", text: body });
    expect(new URL(String(fetch.mock.calls[3][0])).pathname).toBe("/api/delegated-chat/mandate%2Fone");
  });

  it("replays persisted revocation and checks the exact pending send key before verification", async () => {
    const fetch = fetchMock();
    const ended = snap({ phase: "finished", draft: null, revision: 8,
      pending_delivery: { send_key: "delivery-8", text: body },
      events: [{ seq: 4, kind: "draft_revoked", draft_id: "old-draft", text: "localized" }],
    });
    const resolved = snap({ ...ended, revision: 9, pending_delivery: null });
    fetch.mockResolvedValueOnce(json({ mandates: [ended] })).mockResolvedValueOnce(json(resolved));
    const client = new DelegatedSessionState(host, undefined, () => "verify-1");
    await client.refresh();
    expect(client.get().invalidated.has(ended.id)).toBe(true);
    expect(client.act(ended, { action: "verify_delivery", verification: "sent", send_key: "older-key" })).toBeUndefined();
    await client.act(ended, { action: "verify_delivery", verification: "sent", send_key: "delivery-8" });
    expect(client.act(ended, { action: "verify_delivery", verification: "sent", send_key: "delivery-8" })).toBeUndefined();
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({ ...host, request_id: "verify-1",
      expected_revision: 8, action: "verify_delivery", verification: "sent", send_key: "delivery-8" });
  });

  it("binds a closed mandate verification to its current recipient, key and revision across windows", async () => {
    const fetch = fetchMock();
    const second = { ...binding, binding_ref: "second", pending_delivery: { send_key: "B", text: body } };
    const first = { ...binding, pending_delivery: { send_key: "A", text: "other" } };
    const ended = snap({ phase: "finished", draft: null, revision: 8, contacts: [first, second],
      pending_delivery: first.pending_delivery });
    const latest = snap({ ...ended, revision: 9, pending_delivery: null, contacts: [binding, second] });
    const command = { action: "verify_delivery", verification: "sent", send_key: "B", recipient_ref: "second" } as const;
    expect(pendingDeliveries(ended).map(({ delivery }) => delivery.send_key)).toEqual(["A", "B"]);
    expect(delegatedAttention(latest)).toBe(true);
    fetch.mockResolvedValueOnce(json({ mandates: [ended] })).mockResolvedValueOnce(json({ detail: "stale" }, 409))
      .mockResolvedValueOnce(json(latest));
    const client = new DelegatedSessionState(host, undefined, () => "verify-B");
    await client.refresh();
    expect(client.act(ended, { ...command, send_key: "A" })).toBeUndefined();
    expect(client.act(ended, { ...command, recipient_ref: undefined })).toBeUndefined();
    expect(client.act({ ...ended, ...other }, command)).toBeUndefined();
    const sending = client.act(ended, command);
    expect(client.act(ended, { ...command, verification: "not_sent" })).toBeUndefined();
    await sending;
    expect(client.get().error?.conflict).toBe(true);
    expect(client.get().mandates).toEqual([latest]);
    expect(client.act(ended, command)).toBeUndefined();
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({ ...host, ...command,
      expected_revision: 8, request_id: "verify-B" });
  });

  it("isolates two owners and an aborted response even when the server returns another mandate", async () => {
    const fetch = fetchMock();
    const late = deferred<Response>();
    const current = snap({ ...other });
    fetch.mockReturnValueOnce(late.promise).mockResolvedValueOnce(json({ mandates: [current] }))
      .mockResolvedValueOnce(json(current)).mockResolvedValueOnce(json(snap({ id: "another-mandate" })));
    const first = new DelegatedSessionState(host);
    const second = new DelegatedSessionState(other);
    const controller = new AbortController();
    const loading = first.refresh(controller.signal);
    controller.abort();
    await second.refresh();
    late.resolve(json({ mandates: [snap()] }));
    await loading;
    expect(first.get().mandates).toEqual([]);
    expect(second.get().mandates).toEqual([current]);
    await expect(getDelegatedChat(host, current.id)).rejects.toThrow("Invalid delegated-chat snapshot");
    await expect(getDelegatedChat(host, current.id)).rejects.toThrow("Invalid delegated-chat snapshot");
  });

  it("ignores an older receipt projection at the same business revision", async () => {
    const fetch = fetchMock();
    const late = deferred<Response>();
    const draft = { ...snap().draft!, approved: true };
    const newer = snap({ phase: "unknown", draft, events: [{ seq: 8, kind: "receipt", text: "unknown" }] });
    fetch.mockReturnValueOnce(late.promise).mockResolvedValueOnce(json(newer));
    const client = new DelegatedSessionState(host);
    const loading = client.refresh();
    await client.refresh(undefined, newer.id);
    late.resolve(json({ mandates: [snap({ phase: "settling", draft })] }));
    await loading;
    expect(client.get().mandates).toEqual([newer]);
    expect(exactDraftAction("approve", newer)).toBeUndefined();
  });

  it("exposes real bindings only and rejects service errors", async () => {
    const fetch = fetchMock();
    fetch.mockResolvedValueOnce(json({ bindings: [] })).mockResolvedValueOnce(json({ bindings: [binding], contact_discovery: true }))
      .mockResolvedValueOnce(json({ detail: "offline" }, 503));
    await expect(getDelegatedBindings()).resolves.toEqual({ bindings: [], canDiscover: false });
    await expect(getDelegatedBindings()).resolves.toEqual({ bindings: [binding], canDiscover: true });
    await expect(getDelegatedBindings()).rejects.toMatchObject({ ginnoStatus: 503 });
  });

  it("uses a scoped opaque contact selection without passing a display label as an identity", async () => {
    const fetch = fetchMock();
    const contact = { instance_id: "shim", contact_ref: "temporary", peer_label: "Lee", account_label: "Work", detail: "1002" };
    fetch.mockResolvedValueOnce(json({ contacts: [contact] })).mockResolvedValueOnce(json(binding))
      .mockResolvedValueOnce(json({ ...binding, instance_id: "other" }));
    const { signal } = new AbortController();
    await expect(discoverDelegatedContacts(host, "1002", signal)).resolves.toEqual([contact]);
    await expect(bindDelegatedContact(host, contact, signal)).resolves.toEqual(binding);
    await expect(bindDelegatedContact(host, contact, signal)).rejects.toThrow("Invalid delegated-chat binding");
    expect(fetch.mock.calls.slice(0, 2).map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { ...host, query: "1002" }, { ...host, instance_id: "shim", contact_ref: "temporary" },
    ]);
  });

  it("preserves the affected adapter and authorizes it under the same owner", async () => {
    const fetch = fetchMock();
    const detail = { code: "CONTACT_AUTH_REQUIRED", message: "reauthorize", instance_id: "shim" };
    fetch.mockResolvedValueOnce(json(detail, 401)).mockResolvedValueOnce(json({ authorized: true }))
      .mockResolvedValueOnce(json({ authorized: false }));
    const { signal } = new AbortController();
    await expect(discoverDelegatedContacts(host, "", signal)).rejects.toMatchObject({ ginnoStatus: 401, cause: detail });
    await expect(authorizeDelegatedContacts(host, "shim", signal)).resolves.toBeUndefined();
    expect(new URL(String(fetch.mock.calls[1][0])).pathname).toBe("/api/delegated-chat/contacts/authorize");
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({ ...host, instance_id: "shim" });
    await expect(authorizeDelegatedContacts(host, "shim", signal)).rejects.toThrow("authorization did not complete");
  });

  it("routes private guidance, model trials and takeover through separate, scoped actions", async () => {
    const fetch = fetchMock();
    const question = snap({ phase: "decision", question: "May I confirm?", draft: null });
    const running = snap({ phase: "running", revision: 3, draft: null, events: [{ seq: 1, kind: "private", text: "回答只谈时间" }] });
    const taken = snap({ phase: "taken", revision: 4, draft: null });
    fetch.mockResolvedValueOnce(json({ mandates: [question] })).mockResolvedValueOnce(json(running))
      .mockResolvedValueOnce(json({ text: "试说" })).mockResolvedValueOnce(json({ text: "提炼" })).mockResolvedValueOnce(json(taken));
    const requestId = vi.fn().mockReturnValueOnce("guide").mockReturnValueOnce("take");
    const client = new DelegatedSessionState(host, undefined, requestId);
    await client.refresh();
    await client.act(question, { action: "guide", text: "回答只谈时间" });
    await expect(trialDelegatedChat(host, running, { action: "preview", trial: "几点开始？", profile }, "try")).resolves.toBe("试说");
    await expect(trialDelegatedChat(host, running, { action: "distill", samples: profile.samples }, "sample")).resolves.toBe("提炼");
    expect(client.get().mandates).toEqual([running]);
    await client.act(running, { action: "take_over" });
    expect(client.get().mandates).toEqual([taken]);
    expect(fetch.mock.calls.slice(1).map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { ...host, expected_revision: 2, request_id: "guide", action: "guide", text: "回答只谈时间" },
      { ...host, expected_revision: 3, request_id: "try", action: "preview", trial: "几点开始？", profile },
      { ...host, expected_revision: 3, request_id: "sample", action: "distill", samples: profile.samples },
      { ...host, expected_revision: 3, request_id: "take", action: "take_over" },
    ]);
  });

  it("scopes owner events and keeps source-backed execution separate from external messages", () => {
    const listener = vi.fn();
    const unsubscribe = subscribeDelegatedUpdates(listener);
    const update = { ...host, mandate_id: "m" };
    try {
      expect(dispatchDelegatedUpdate(other.session_id, update)).toBe(false);
      expect(dispatchDelegatedUpdate(host.session_id, { ...update, mandate_id: "" })).toBe(false);
      expect(dispatchDelegatedUpdate(host.session_id, update)).toBe(true);
      expect(listener).toHaveBeenCalledTimes(1);
      expect(listener).toHaveBeenCalledWith(update);
    } finally { unsubscribe(); }

    const events: DelegatedEvent[] = [
      { seq: 1, kind: "incoming", text: "客户端几点？", external_id: "a" },
      { seq: 2, kind: "turn", text: "开始拟稿", turn_id: "t", ref_ids: ["a"] },
      { seq: 3, kind: "incoming", text: "是服务端", external_id: "b" },
      { seq: 4, kind: "tool", text: "读取已授权文件", turn_id: "t" },
      { seq: 5, kind: "steering", text: "localized text", turn_id: "t", ref_ids: ["a", "b"] },
      { seq: 6, kind: "append", text: "another locale", turn_id: "u" },
      { seq: 7, kind: "private", text: "只发时间" },
      { seq: 8, kind: "receipt", text: "未知", status: "unknown", send_key: "send" },
      { seq: 9, kind: "outgoing", text: body, status: "accepted", turn_id: "t", send_key: "send" },
      { seq: 10, kind: "receipt", text: "回声", send_key: "send" },
    ];
    const timeline = projectDelegatedTimeline(events);
    expect(timeline.external.map(({ kind }) => kind)).toEqual(["incoming", "incoming", "outgoing"]);
    expect(timeline.local.map(({ kind }) => kind)).toEqual(["append", "private"]);
    expect(timeline.replies.get(9)?.map(({ seq }) => seq)).toEqual([2, 4, 5, 8, 10]);
    expect(timeline.replies.get(9)?.[2].ref_ids?.map((id) => timeline.byRef.get(id)?.text)).toEqual(["客户端几点？", "是服务端"]);
  });

  it("associates old replies using covered inputs and preserves the current draft separately", () => {
    const events: DelegatedEvent[] = [
      { seq: 1, kind: "turn", text: "拟稿完成", ref_ids: [], turn_id: "first", action: "reply" },
      { seq: 2, kind: "outgoing", text: "你好", ref_ids: [] },
      { seq: 3, kind: "tool", text: '{"tool":"read_file","id":"sheet","path":"agenda.md"}', turn_id: "second" },
      { seq: 4, kind: "turn", text: "拟稿完成", ref_ids: ["reply"], turn_id: "third", action: "reply", evidence: ["sheet"] },
      { seq: 5, kind: "outgoing", text: "明天见", ref_ids: ["reply"] },
      { seq: 6, kind: "turn", text: "拟稿完成", ref_ids: [], turn_id: "draft", action: "reply", revision: 3 },
    ];
    const timeline = projectDelegatedTimeline(events, { ...snap().draft!, revision: 3 });
    expect(timeline.replies.get(2)?.map(({ seq }) => seq)).toEqual([1]);
    expect(timeline.replies.get(5)?.map(({ seq }) => seq)).toEqual([3, 4]);
    expect(timeline.current.map(({ seq }) => seq)).toEqual([6]);
    expect(timeline.local).toEqual([]);
  });
});
