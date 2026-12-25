/**
 * 私有记忆 API 客户端（agent-product-review §3/§6）。
 * 重点：URL/方法/体精确、If-Match 版本头、非 2xx 抛 ApiError（结构化 code / current_revision）、
 * 策略只提交 memory_policy、normalizePolicy 缺键回默认且丢弃坏值。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import {
  ApiError, DEFAULT_MEMORY_POLICY, acceptAgentDraft, buildAgentDraft, createAgentMemory, deleteAgentMemory,
  getAgentWithPolicy, importAgentMemory, listAgentDrafts, listAgentMemories, listTeamMemoryCandidates,
  listTeamPrivateMemoryGrants, normalizePolicy, policyWarnings,
  rejectAgentDraft, reviewTeamMemoryCandidates, saveMemoryPolicy, setMainPrivateMemory, setMemberPrivateMemory,
  shareAgentMemory, updateAgentMemory,
} from "./agentMemory";

const API = "http://127.0.0.1:8787/api";
const LOCALE = { "X-Ginno-Language": "zh-CN" };
const WRITE = { ...LOCALE, "Content-Type": "application/json" };
const AGENT = `${API}/agents/dev`;

let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => { fetchMock = vi.fn(); vi.stubGlobal("fetch", fetchMock); });
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

function ok(body: unknown, headers: Record<string, string> = {}) {
  fetchMock.mockResolvedValue({ ok: true, status: 200, json: async () => body, headers: new Headers(headers) });
}
function fail(status: number, body: unknown) {
  fetchMock.mockResolvedValue({ ok: false, status, json: async () => body });
}
function one(): [string, RequestInit] {
  expect(fetchMock).toHaveBeenCalledTimes(1);
  return fetchMock.mock.calls[0] as [string, RequestInit];
}
/** 多次调用的用例：取最后一次。 */
function last(): [string, RequestInit] {
  const calls = fetchMock.mock.calls as [string, RequestInit][];
  return calls[calls.length - 1];
}

describe("读取", () => {
  it("listAgentMemories：分页参数进入 query，agentId 被编码", async () => {
    ok({ ok: true, agent_id: "a b", revision: 3, total: 0, entries: [], pool_entries: 0 });
    await listAgentMemories("a b", 20, 40);
    const [url, init] = one();
    expect(url).toBe(`${API}/agents/a%20b/memories?limit=20&offset=40`);
    expect(init.method ?? "GET").toBe("GET");
    expect(init.headers).toEqual(LOCALE);
  });
  it("getAgentWithPolicy / listAgentDrafts：精确路径", async () => {
    ok({ id: "dev" }); await getAgentWithPolicy("dev");
    expect(one()[0]).toBe(AGENT);
    fetchMock.mockClear();
    ok({ ok: true, drafts: [] }); await listAgentDrafts("dev");
    expect(one()[0]).toBe(`${AGENT}/drafts`);
  });
});

describe("写入与版本头", () => {
  it("createAgentMemory：POST 文本 + pinned", async () => {
    ok({ ok: true, entry: { id: "x" } });
    await createAgentMemory("dev", "fact", true);
    const [url, init] = one();
    expect([url, init.method, init.body, init.headers]).toEqual([`${AGENT}/memories`, "POST", JSON.stringify({ text: "fact", pinned: true }), WRITE]);
  });
  it("updateAgentMemory：If-Match 带引号的 revision；不带 revision 不发头", async () => {
    ok({ ok: true, entry: {} });
    await updateAgentMemory("dev", "e1", { text: "t" }, 4);
    let [url, init] = one();
    expect(url).toBe(`${AGENT}/memories/e1`);
    expect(init.method).toBe("PATCH");
    expect((init.headers as Record<string, string>)["If-Match"]).toBe('"4"');
    expect(JSON.parse(init.body as string)).toEqual({ text: "t" });
    fetchMock.mockClear();
    await updateAgentMemory("dev", "e1", { pinned: true });
    [url, init] = one();
    expect((init.headers as Record<string, string>)["If-Match"]).toBeUndefined();
  });
  it("deleteAgentMemory：DELETE + If-Match，无 body", async () => {
    ok({ ok: true, deleted: "e1" });
    await deleteAgentMemory("dev", "e1", 2);
    const [, init] = one();
    expect(init.method).toBe("DELETE");
    expect((init.headers as Record<string, string>)["If-Match"]).toBe('"2"');
    expect(init.body).toBeUndefined();
  });
  it("shareAgentMemory：必须带 confirm:true", async () => {
    ok({ ok: true, shared: true, duplicate: false });
    await shareAgentMemory("dev", "e1", 1);
    const [url, init] = one();
    expect(url).toBe(`${AGENT}/memories/e1/share`);
    expect(JSON.parse(init.body as string)).toEqual({ confirm: true });
  });
  it("importAgentMemory：POST 无 body", async () => {
    ok({ ok: true, entry: {} });
    await importAgentMemory("dev", "old");
    const [url, init] = one();
    expect(url).toBe(`${AGENT}/memories/old/import`);
    expect(init.method).toBe("POST");
    expect(init.body).toBeUndefined();
  });
  it("drafts：build/accept/reject 精确路径；accept 有 content 才带 body 字段", async () => {
    ok({ ok: true, draft: { id: "a-1" } }); await buildAgentDraft("dev");
    expect(last()[0]).toBe(`${AGENT}/drafts`);
    ok({ ok: true, entry_id: "n" }); await acceptAgentDraft("dev", "a-1", "- x");
    expect(last()[0]).toBe(`${AGENT}/drafts/a-1/accept`);
    expect(JSON.parse(last()[1].body as string)).toEqual({ content: "- x" });
    ok({ ok: true }); await acceptAgentDraft("dev", "a-1");
    expect(JSON.parse(last()[1].body as string)).toEqual({});
    ok({ ok: true }); await rejectAgentDraft("dev", "a-1");
    expect(last()[0]).toBe(`${AGENT}/drafts/a-1/reject`);
  });
});

describe("错误处理", () => {
  it("非 2xx → ApiError 带 status 与结构化 code / current_revision", async () => {
    fail(409, { code: "revision_conflict", message: "entry changed since it was read", current_revision: 7, retryable: true });
    const err = await updateAgentMemory("dev", "e1", { text: "t" }, 3).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect([err.status, err.code, err.currentRevision, err.message])
      .toEqual([409, "revision_conflict", 7, "entry changed since it was read"]);
  });
  it("ok:false 的保存 → ApiError(422) 且不返回 agent", async () => {
    ok({ ok: false, error: "memory_policy.capture must be one of ..." });
    await expect(saveMemoryPolicy("dev", DEFAULT_MEMORY_POLICY)).rejects.toMatchObject({ status: 422, message: "memory_policy.capture must be one of ..." });
    const [url, init] = one();
    expect([url, init.method]).toEqual([AGENT, "PUT"]);
    // 只提交 memory_policy，不带其它 agent 字段（服务端合并）
    expect(Object.keys(JSON.parse(init.body as string))).toEqual(["memory_policy"]);
  });
  it("保存成功返回 agent", async () => {
    ok({ ok: true, agent: { id: "dev", memory_policy: DEFAULT_MEMORY_POLICY } });
    expect(await saveMemoryPolicy("dev", DEFAULT_MEMORY_POLICY)).toMatchObject({ id: "dev" });
  });
});

describe("normalizePolicy / policyWarnings（纯逻辑）", () => {
  it("缺键回默认，坏值丢弃，合法值保留", () => {
    expect(normalizePolicy(undefined)).toEqual(DEFAULT_MEMORY_POLICY);
    expect(normalizePolicy({ capture: "review", read_global: false } as never))
      .toEqual({ ...DEFAULT_MEMORY_POLICY, capture: "review", read_global: false });
    expect(normalizePolicy({ capture: "sometimes", read_private: "yes", write_target: 3, team_private: true } as never))
      .toEqual({ ...DEFAULT_MEMORY_POLICY, team_private: true });
  });
  it("提示只在互斥组合时出现（以老的先审策略为基线）", () => {
    const legacy = { ...DEFAULT_MEMORY_POLICY, capture: "auto" as const, write_target: "review" as const };
    expect(policyWarnings(legacy, true)).toEqual([]);
    expect(policyWarnings({ ...legacy, capture: "off", write_target: "agent" }, true)).toHaveLength(1);
    expect(policyWarnings({ ...legacy, capture: "off" }, true)).toHaveLength(0); // review 下没有「仍按策略写入」的矛盾
    expect(policyWarnings({ ...legacy, team_private: true, read_private: false }, false)).toHaveLength(1);
  });
  it("新建 / 新装默认全自动：auto-save × agent，提示说明纠正冲突仍待审且可撤销", () => {
    expect(DEFAULT_MEMORY_POLICY).toMatchObject({ capture: "auto-save", write_target: "agent" });
    expect(policyWarnings(DEFAULT_MEMORY_POLICY, true)).toEqual([expect.stringContaining("仍进待审")]);
    expect(policyWarnings(DEFAULT_MEMORY_POLICY, false)).toEqual([expect.stringContaining("can be undone")]);
  });
  it("auto-save 的两条去向提示", () => {
    const as = { ...DEFAULT_MEMORY_POLICY, capture: "auto-save" as const };
    expect(policyWarnings({ ...as, write_target: "review" }, true)).toEqual([expect.stringContaining("不会自动应用")]);
    expect(policyWarnings({ ...as, capture: "auto" }, true)).toEqual([]);
  });
});

describe("团队记忆（api/team_memory.py 客户端）", () => {
  const TEAM = `${API}/teams/t%201`;
  it("候选列表 / 审核：accept 带 confirm:true，team 目标只在显式传入时出现", async () => {
    ok({ ok: true, team_id: "t 1", total: 0, candidates: [] });
    await listTeamMemoryCandidates("t 1");
    expect(last()[0]).toBe(`${TEAM}/memory-candidates`);

    ok({ ok: true, resolved: [], pending: 0 });
    await reviewTeamMemoryCandidates("t 1", ["a", "b"], "accept");
    let [url, init] = last();
    expect([url, init.method, JSON.parse(init.body as string)])
      .toEqual([`${TEAM}/memory-candidates/review`, "POST", { ids: ["a", "b"], action: "accept", target: "notes", confirm: true }]);

    await reviewTeamMemoryCandidates("t 1", ["a"], "reject");
    [url, init] = last();
    expect(JSON.parse(init.body as string)).toEqual({ ids: ["a"], action: "reject", target: "notes", confirm: false });

    await reviewTeamMemoryCandidates("t 1", ["a"], "accept", "team");
    [url, init] = last();
    expect(JSON.parse(init.body as string)).toMatchObject({ target: "team", confirm: true });
  });
  it("授权：成员 / 主会话各自端点，PUT 体 = 全量条目 + confirm:true；422 抛 ApiError 带 code", async () => {
    ok({ ok: true, grants: [{ scope: "main", agent_id: "dev", entries: ["x"], stale_entries: [] }] });
    expect((await listTeamPrivateMemoryGrants("t 1")).grants[0].scope).toBe("main");

    ok({ ok: true, instance_id: "ai_1", granted: ["x"] });
    await setMemberPrivateMemory("t 1", "ai_1", ["x"]);
    let [url, init] = last();
    expect([url, init.method, JSON.parse(init.body as string)])
      .toEqual([`${TEAM}/members/ai_1/private-memory`, "PUT", { entries: ["x"], confirm: true }]);

    ok({ ok: true, granted: [] });
    await setMainPrivateMemory("t 1", []);
    [url, init] = last();
    expect([url, JSON.parse(init.body as string)]).toEqual([`${TEAM}/private-memory`, { entries: [], confirm: true }]);

    fail(422, { code: "unknown_entries", message: "entries must be live memory ids", ids: ["nope"] });
    await expect(setMemberPrivateMemory("t 1", "ai_1", ["nope"])).rejects.toMatchObject({ status: 422, code: "unknown_entries" });
  });
});

import { allAgentMemories, editMemories, previewMemory, readGlobal, readIndex, readVersion, writeGlobal, writeIndex } from "./agentMemory";

describe("V6 versioned documents", () => {
  function page(revision:number, ids:string[], total = 3, agent_id = "dev") {
    const data = {ok:true,agent_id,revision,total,entries:ids.map(id => ({id,revision,text:id}))};
    fetchMock.mockResolvedValueOnce({ok:true,status:200,json:async () => data});
  }
  it("restarts changing snapshots and advances by actual page size", async () => {
    page(1,["old"]); page(2,["b","c"]); page(2,["a","b"]); page(2,["c"]);
    const all = await allAgentMemories("dev");
    expect(all.entries.map(e => e.id)).toEqual(["a","b","c"]);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([0,1,0,2].map(n => `${AGENT}/memories?limit=200&offset=${n}`));
  });
  it("rejects wrong agent, duplicate rows or stalled pagination", async () => {
    page(1,["x"],1,"other"); page(1,["x","x"],2); page(1,[]);
    await expect(allAgentMemories("dev")).rejects.toMatchObject({code:"revision_conflict"});
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
  it("sends only changed entry fields with list revision and row revisions",async () => {
    ok({ok:true});
    const row = {id:"e1",revision:3,text:"one",pinned:true};
    await editMemories("a b",12,[row]);
    const [url,init] = one();
    expect(url).toBe(`${API}/agents/a%20b/memories`);
    expect(init).toMatchObject({method:"PATCH",headers:{"If-Match":'"12"'}});
    expect(JSON.parse(String(init.body))).toEqual({entries:[{id:"e1",revision:3,text:"one"}]});
  });
  it("keeps index, current global document and backup requests separate",async () => {
    ok({ok:true}); await readIndex("dev"); expect(last()[0]).toBe(`${AGENT}/memory/index`);
    await writeIndex("dev","hash"," \n","tail\n");
    expect(last()[1]).toMatchObject({method:"PUT",headers:{"If-Match":'"hash"'},body:JSON.stringify({before:" \n",after:"tail\n"})});
    await readGlobal(); expect(last()[0]).toBe(`${API}/memory/document`);
    await readVersion("v&1"); expect(last()[0]).toBe(`${API}/memory/document?version_id=v%261`);
    await writeGlobal("orig","next"); expect(last()[0]).toBe(`${API}/memory/document`);
    expect(last()[1]).toMatchObject({method:"PUT",headers:{"If-Match":'"orig"'},body:JSON.stringify({content:"next"})});
    await expect(writeGlobal("", "wrong")).rejects.toThrow();
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });
  it("does not retry a conflicting write or accept a preview for a different agent",async () => {
    fail(409,{code:"revision_conflict"}); await expect(writeGlobal("old","draft")).rejects.toMatchObject({code:"revision_conflict"});
    expect(fetchMock).toHaveBeenCalledTimes(1);
    ok({ok:true,agent_id:"other",simulation:true}); await expect(previewMemory("dev")).rejects.toThrow();
    expect(last()[0]).toBe(`${AGENT}/memory/preview`);
  });
});
