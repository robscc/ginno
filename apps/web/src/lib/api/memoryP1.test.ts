/**
 * memoryP1 客户端（契约 §3.2）：方法 / 路径 / 请求体 / If-Match、错误体解包为 MemoryP1Error、
 * locateSource 的事件形状、factOfEntry 缺省规则。fetch 全程打桩，不发网络。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const fetchMock = vi.fn();
beforeEach(() => { fetchMock.mockReset(); vi.stubGlobal("fetch", fetchMock); });
afterEach(() => { vi.unstubAllGlobals(); });

import {
  MemoryP1Error, captureFromMessage, distillHistory, distillPool, factOfEntry, getEntrySources, getFactStatus, getP1Config,
  importHindsight, listChanges, listHistorySessions, listProposals, locateSource, reviewProposal, saveP1Config, setFactState,
  getSessionTurns, unpackErrorBody, type HistorySession, type Proposal,
} from "./memoryP1";

const ok = <T>(body: T) => ({ ok: true, status: 200, json: async () => body }) as unknown as Response;
const fail = (status: number, body: unknown) => ({ ok: false, status, json: async () => body }) as unknown as Response;
const lastCall = () => fetchMock.mock.calls.at(-1) as [string, RequestInit];
const bodyOf = (init: RequestInit) => JSON.parse(String(init.body));

describe("路径 / 方法 / 请求体", () => {
  it("capture：POST …/memory/capture，body 原样", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, target: "review", proposals: [], fallback: true, request_id: "r1" }));
    const r = await captureFromMessage("dev", { session_id: "s1", turn_id: "t1", role: "user", request_id: "r1" });
    const [url, init] = lastCall();
    expect([url, init.method]).toEqual(["http://127.0.0.1:8787/api/agents/dev/memory/capture", "POST"]);
    expect(bodyOf(init)).toEqual({ session_id: "s1", turn_id: "t1", role: "user", request_id: "r1" });
    expect(r.target).toBe("review");
  });

  it("status：GET，session_id 走查询参数并解包 .status", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, status: { agent_id: "dev" } }));
    const s = await getFactStatus("dev", { session_id: "a/b" });
    const [url, init] = lastCall();
    expect(url).toBe("http://127.0.0.1:8787/api/agents/dev/memory/status?session_id=a%2Fb");
    expect(init.method).toBeUndefined();
    expect(init.body).toBeUndefined();
    expect(init.headers).not.toHaveProperty("Content-Type"); // GET 不带 Content-Type
    expect(s.agent_id).toBe("dev");
  });

  it("proposals / changes / history / turns：查询参数与解包", async () => {
    fetchMock.mockResolvedValueOnce(ok({ ok: true, proposals: [{ id: "p1" }], pending: 1 }));
    expect((await listProposals("dev", "pending")).proposals).toEqual([{ id: "p1" }]);
    expect(lastCall()[0].endsWith("/agents/dev/memory/proposals?status=pending")).toBe(true);

    fetchMock.mockResolvedValueOnce(ok({ ok: true, changes: [], has_more: true }));
    expect((await listChanges("dev", { limit: 20, before_id: "c9" })).has_more).toBe(true);
    expect(lastCall()[0].endsWith("/agents/dev/memory/changes?limit=20&before_id=c9")).toBe(true);

    fetchMock.mockResolvedValueOnce(ok({ ok: true, sessions: [{ session_id: "s" }] }));
    expect(await listHistorySessions("dev", { include_archived: true })).toEqual([{ session_id: "s" }]);
    expect(lastCall()[0].endsWith("/agents/dev/memory/history/sessions?include_archived=true")).toBe(true);

    fetchMock.mockResolvedValueOnce(ok({ ok: true, turns: [] }));
    expect(await getSessionTurns("dev", "s 1")).toEqual([]);
    expect(lastCall()[0].endsWith("/agents/dev/memory/history/sessions/s%201/turns")).toBe(true);
  });

  it("distill：history 带 session_ids；pool 不带", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, run_id: "r", trigger: "history", samples: 3, proposals: [], skipped: "", reused: false }));
    await distillHistory("dev", ["s1", "s2"], { kinds: ["preference"], request_id: "rq" });
    expect(bodyOf(lastCall()[1])).toEqual({ trigger: "history", session_ids: ["s1", "s2"], kinds: ["preference"], request_id: "rq" });
    await distillPool("dev");
    expect(bodyOf(lastCall()[1])).toEqual({ trigger: "pool" });
  });

  it("review：action 进 body，路径带 proposal id", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, proposal: {} as Proposal, entry: null, superseded_ids: [], revision: 2 }));
    await reviewProposal("dev", "p/1", "merge", { merge_into: "e1", text: "x" });
    const [url, init] = lastCall();
    expect(url.endsWith("/agents/dev/memory/proposals/p%2F1/review")).toBe(true);
    expect(bodyOf(init)).toEqual({ action: "merge", merge_into: "e1", text: "x" });
  });

  it("config：PUT 带 If-Match \"<version>\"；不带 expectedVersion 时不带该头", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, config: { version: 3 } }));
    const c = await saveP1Config("dev", { idle_minutes: 30 }, 2);
    const [, init] = lastCall();
    expect(init.method).toBe("PUT");
    expect((init.headers as Record<string, string>)["If-Match"]).toBe('"2"');
    expect(bodyOf(init)).toEqual({ idle_minutes: 30 });
    expect(c.version).toBe(3);
    await saveP1Config("dev", { idle_minutes: 30 });
    expect((lastCall()[1].headers as Record<string, string>)["If-Match"]).toBeUndefined();
    fetchMock.mockResolvedValue(ok({ ok: true, config: { version: 1 } }));
    expect(await getP1Config("dev")).toEqual({ version: 1 });
    expect(lastCall()[0].endsWith("/agents/dev/memory/config")).toBe(true);
  });

  it("hindsight import / sources / archive & restore", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, proposals: [], bank: "b" }));
    await importHindsight("dev", { session_id: "s1", confirm: true });
    expect(lastCall()[0].endsWith("/agents/dev/memory/hindsight/import")).toBe(true);
    expect(bodyOf(lastCall()[1])).toEqual({ session_id: "s1", confirm: true });

    fetchMock.mockResolvedValue(ok({ ok: true, entry_id: "e", sources: [] }));
    await getEntrySources("dev", "e");
    expect(lastCall()[0].endsWith("/agents/dev/memories/e/sources")).toBe(true);

    fetchMock.mockResolvedValue(ok({ ok: true, entry: { id: "e" } }));
    await setFactState("dev", "e", "archived", 4);
    expect(lastCall()[0].endsWith("/agents/dev/memories/e/archive")).toBe(true);
    expect((lastCall()[1].headers as Record<string, string>)["If-Match"]).toBe('"4"');
    await setFactState("dev", "e", "effective");
    expect(lastCall()[0].endsWith("/agents/dev/memories/e/restore")).toBe(true);
  });

  it("agentId 里的特殊字符被转义", async () => {
    fetchMock.mockResolvedValue(ok({ ok: true, status: {} }));
    await getFactStatus("a b");
    expect(lastCall()[0]).toContain("/agents/a%20b/memory/status");
  });
});

describe("错误体解包 → MemoryP1Error", () => {
  it("FastAPI {detail:{code,message,...}}：status/code/body 齐全，message 取 detail.message", async () => {
    fetchMock.mockResolvedValue(fail(409, { detail: { code: "memory_changed", message: "changed", current_revision: 9, retryable: true } }));
    const err = await reviewProposal("dev", "p1", "accept").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(MemoryP1Error);
    const e = err as MemoryP1Error;
    expect([e.status, e.code, e.message]).toEqual([409, "memory_changed", "changed"]);
    expect(e.body).toEqual({ code: "memory_changed", message: "changed", current_revision: 9, retryable: true });
  });

  it("无 detail 的 {code,message} 与字符串 detail / 非 JSON 体", async () => {
    expect(unpackErrorBody({ code: "capture_off", message: "off" })).toEqual({ code: "capture_off", message: "off" });
    expect(unpackErrorBody({ detail: "oops" })).toEqual({ code: "http_error", message: "oops" });
    expect(unpackErrorBody({ detail: { message: "no code" } })).toEqual({ code: "http_error", message: "no code" });
    fetchMock.mockResolvedValue({ ok: false, status: 503, json: async () => { throw new Error("not json"); } } as unknown as Response);
    const err = (await getFactStatus("dev").catch((e: unknown) => e)) as MemoryP1Error;
    expect([err.status, err.code]).toEqual([503, "http_error"]);
    expect(err.message).toBe("HTTP 503");
  });
});

describe("factOfEntry / locateSource", () => {
  const base = { id: "e1", text: "x", revision: 1, created: 1, updated: 1, source_session: null, turn_id: null, actor: "user", pinned: false, summary: "" };

  it("无侧车字段的条目 = fact / effective；带字段则原样", () => {
    const f = factOfEntry(base);
    expect([f.kind, f.state, f.sources, f.reason]).toEqual(["fact", "effective", [], ""]);
    const g = factOfEntry({ ...base, kind: "preference", state: "archived", reason: "archived" });
    expect([g.kind, g.state, g.reason]).toEqual(["preference", "archived", "archived"]);
  });

  it("locateSource：message_id 优先，缺失退化到 turn_id；事件名 ginno:open-session", () => {
    const seen: Array<{ type: string; detail: unknown }> = [];
    vi.stubGlobal("window", { dispatchEvent: (ev: { type: string; detail: unknown }) => { seen.push(ev); return true; } });
    vi.stubGlobal("CustomEvent", class { type: string; detail: unknown; constructor(t: string, o: { detail: unknown }) { this.type = t; this.detail = o.detail; } });
    const ref = { session_id: "s1", turn_id: "u1", message_id: "m1", role: "user" as const, excerpt: "" };
    locateSource(ref);
    locateSource({ ...ref, message_id: null });
    expect(seen.map((e) => [e.type, e.detail])).toEqual([
      ["ginno:open-session", { id: "s1", messageId: "m1" }],
      ["ginno:open-session", { id: "s1", messageId: "u1" }],
    ]);
  });

  it("HistorySession 契约字段 capture_blocker 可为四种值", () => {
    const s: HistorySession = { session_id: "s", title: "", project_slug: "p", updated: 0, turns: 1, archived: false, memory_mode: "native", capture_blocker: "mode_hindsight" };
    expect(s.capture_blocker).toBe("mode_hindsight");
  });
});
