/**
 * api/instincts.ts（Instincts 本能层 API 客户端）单元测试。
 *
 * 打桩策略：桩 globalThis.fetch，**不 mock ./core 的 json**——真实走
 * URLSearchParams 过滤（undefined/空串跳过、0 值保留）与 locale 头合并。
 * i18n provider 桩成固定 locale（zh-CN）。
 *
 * P12（agent-product-review §8.1）：本能不能按智能体隔离——每个函数第一个参数
 * 是 agentId，全部打到 /api/agents/{agentId}/instincts/…；不存在全库入口。
 *
 * 重点分支：agentId/规则 id 路径编码、listInstincts 参数过滤（含
 * min_confidence=0 必须发送）、deleteInstinct 的 hard 缺省 false、runEvolve 只发
 * 三字段（count 不发）、freezeConflict 空数组、导入 preview 标志、policy 部分更新、
 * 深链与默认选人纯函数。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import { BASE } from "./core";
import {
  analyzeInstincts,
  claimLegacyRules,
  createInstinct,
  getInstinctPolicy,
  instinctsHref,
  pickDefaultAgentId,
  updateInstinctPolicy,
  deleteInstinct,
  exportInstincts,
  freezeConflict,
  getObserverState,
  importInstincts,
  listConflicts,
  listEvolveClusters,
  listInstincts,
  listObservations,
  listSkillDrafts,
  getLegacyRules,
  resolveConflict,
  reviewSkillDraft,
  runEvolve,
  updateInstinct,
  type EvolveCluster,
  type Instinct,
  type InstinctBody,
} from "./instincts";

const API = "http://127.0.0.1:8787/api";
const LOCALE_HEADER = { "X-Ginno-Language": "zh-CN" };
const WRITE_HEADERS = { ...LOCALE_HEADER, "Content-Type": "application/json" };

/** 满足 Instinct 必填字段的最小 fixture。 */
const INSTINCT: Instinct = {
  id: "i1",
  trigger: "用户要求中文回复",
  behavior: "始终使用简体中文",
  confidence: 0.9,
  domain: "language",
  scope: "global",
  project_slug: "",
  source: "template",
  status: "active",
  evidence: { observed: 5, applied: 4, uncorrected: 4, corrected: 0, last_seen: "2026-11-15T00:00:00Z" },
  created: "2026-11-01T00:00:00Z",
  updated: "2026-11-15T00:00:00Z",
  evolved_to: null,
};

const BODY: InstinctBody = {
  id: "i1",
  trigger: "用户要求中文回复",
  behavior: "始终使用简体中文",
  confidence: 0.9,
  domain: "language",
  scope: "global",
  project_slug: "",
  source: "manual",
  status: "active",
  evidence: null,
};

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function reply(body: unknown) {
  fetchMock.mockResolvedValue({ json: async () => body });
}

function onlyCall() {
  expect(fetchMock).toHaveBeenCalledTimes(1);
  return fetchMock.mock.calls[0] as [string, RequestInit];
}

/** 断言唯一一次 GET：精确 URL + locale 头 + 无 method/body。 */
function expectGet(url: string) {
  const [got, init] = onlyCall();
  expect(got).toBe(url);
  expect(init.method ?? "GET").toBe("GET");
  expect(init.body).toBeUndefined();
  expect(init.headers).toEqual(LOCALE_HEADER);
}

/** GET + query 精确参数集深比较。 */
function expectGetQuery(url: string, params: Record<string, string>) {
  expectGet(url);
  expect(Object.fromEntries(new URL(url).searchParams)).toEqual(params);
}

/** 断言唯一一次写请求：URL、method、JSON body 深比较、双头。 */
function expectWrite(method: "POST" | "PUT" | "DELETE", path: string, body: unknown) {
  const [url, init] = onlyCall();
  expect(url).toBe(`${API}${path}`);
  expect(init.method).toBe(method);
  expect(typeof init.body).toBe("string");
  expect(JSON.parse(init.body as string)).toEqual(body);
  expect(init.headers).toEqual(WRITE_HEADERS);
}

const A = "dev";
const R = `${API}/agents/${A}/instincts`;

describe("BASE 回落（node 无 window）", () => {
  it("BASE 为 127.0.0.1:8787/api", () => {
    expect(BASE).toBe(API);
  });
});

describe("按智能体寻址（P12）", () => {
  it("agentId 进路径并编码；请求只打该智能体的前缀", async () => {
    reply([INSTINCT]);
    await expect(listInstincts("a/b")).resolves.toEqual([INSTINCT]);
    expectGet(`${API}/agents/a%2Fb/instincts`);
  });

  it("没有任何不带 agentId 的全库入口（旧 /api/instincts 不再被调用）", async () => {
    reply([]);
    await listInstincts(A);
    const [url] = onlyCall();
    expect(url).not.toBe(`${API}/instincts`);
    expect(url.startsWith(R)).toBe(true);
  });
});

describe("listInstincts 参数过滤", () => {
  it("不传 params：URL 不带 '?'", async () => {
    reply([INSTINCT]);
    await expect(listInstincts(A)).resolves.toEqual([INSTINCT]);
    expectGet(R);
  });

  it("空对象等价于不传", async () => {
    reply([]);
    await expect(listInstincts(A, {})).resolves.toEqual([]);
    expectGet(R);
  });

  it("全参数：过滤项都进 query", async () => {
    reply([]);
    await listInstincts(A, {
      project_slug: "ginno",
      status: "active",
      domain: "language",
      min_confidence: 0.7,
    });
    expectGetQuery(
      `${R}?project_slug=ginno&status=active&domain=language&min_confidence=0.7`,
      { project_slug: "ginno", status: "active", domain: "language", min_confidence: "0.7" },
    );
  });

  it("undefined 值被跳过", async () => {
    reply([]);
    await listInstincts(A, { status: "active", domain: undefined });
    expectGetQuery(`${R}?status=active`, { status: "active" });
  });

  it("空串值被跳过（v !== '' 守卫）", async () => {
    reply([]);
    await listInstincts(A, { project_slug: "", status: "pending" });
    expectGetQuery(`${R}?status=pending`, { status: "pending" });
  });

  it("min_confidence=0 必须发送（0 不是 undefined/空串）", async () => {
    reply([]);
    await listInstincts(A, { min_confidence: 0 });
    expectGetQuery(`${R}?min_confidence=0`, { min_confidence: "0" });
  });

  it("project_slug 特殊字符经 URLSearchParams 编码", async () => {
    reply([]);
    await listInstincts(A, { project_slug: "a b&c" });
    const [url] = onlyCall();
    expect(Object.fromEntries(new URL(url).searchParams)).toEqual({ project_slug: "a b&c" });
  });
});

describe("observations / observer", () => {
  it("listObservations：缺省 limit=50", async () => {
    reply([]);
    await expect(listObservations(A)).resolves.toEqual([]);
    expectGetQuery(`${R}/observations?limit=50`, { limit: "50" });
  });

  it("listObservations：自定义 limit", async () => {
    const rows = [{ ts: 1, kind: "correction" }];
    reply(rows);
    await expect(listObservations(A, 10)).resolves.toEqual(rows);
    expectGetQuery(`${R}/observations?limit=10`, { limit: "10" });
  });

  it("getObserverState：GET observer-state，状态透传", async () => {
    const state = {
      agent_id: A,
      enabled: true,
      learn: true,
      apply: false,
      offset: 10,
      total: 20,
      fresh: 3,
      last_analyze_ts: 1_700_000_000,
      last_error: "",
      observer_model: "glm",
      resolved_provider: "glm",
      min_observations: 3,
      correction_min_observations: 1,
      analyze_gap_min: 30,
      legacy: { rules: 2, observations: 4, frozen: true, present: false },
    };
    reply(state);
    await expect(getObserverState(A)).resolves.toEqual(state);
    expectGet(`${R}/observer-state`);
  });

  it("analyzeInstincts：POST analyze，无 body 但带 Content-Type 头", async () => {
    const result = { ok: true, fresh: 3, created: 1, reinforced: 2, processed: 3 };
    reply(result);
    await expect(analyzeInstincts(A)).resolves.toEqual(result);
    const [url, init] = onlyCall();
    expect(url).toBe(`${R}/analyze`);
    expect(init.method).toBe("POST");
    expect(init.body).toBeUndefined();
    expect(init.headers).toEqual(WRITE_HEADERS);
  });

  it("analyzeInstincts：skipped 节流响应透传", async () => {
    const result = { ok: false, skipped: "learn-disabled" };
    reply(result);
    await expect(analyzeInstincts(A)).resolves.toEqual(result);
  });
});

describe("instinct CRUD", () => {
  it("createInstinct：POST 前缀根，body 原样深比较", async () => {
    reply(INSTINCT);
    await expect(createInstinct(A, BODY)).resolves.toEqual(INSTINCT);
    expectWrite("POST", `/agents/${A}/instincts`, BODY);
  });

  it("updateInstinct：PUT /{id}，body 原样", async () => {
    const updated = { ...INSTINCT, behavior: "新行为", updated: "2026-11-15T01:00:00Z" };
    reply(updated);
    await expect(updateInstinct(A, "i1", BODY)).resolves.toEqual(updated);
    expectWrite("PUT", `/agents/${A}/instincts/i1`, BODY);
  });

  it("updateInstinct：id 含特殊字符须编码", async () => {
    reply(INSTINCT);
    await updateInstinct(A, "i/1", BODY);
    const [url] = onlyCall();
    expect(url).toBe(`${R}/i%2F1`);
  });

  it("deleteInstinct：缺省 hard=false 进 query，DELETE 带双头无 body", async () => {
    reply({ ok: true });
    await expect(deleteInstinct(A, "i1")).resolves.toEqual({ ok: true });
    const [url, init] = onlyCall();
    expect(url).toBe(`${R}/i1?hard=false`);
    expect(Object.fromEntries(new URL(url).searchParams)).toEqual({ hard: "false" });
    expect(init.method).toBe("DELETE");
    expect(init.body).toBeUndefined();
    expect(init.headers).toEqual(WRITE_HEADERS);
  });

  it("deleteInstinct：hard=true 显式覆盖", async () => {
    reply({ ok: true });
    await deleteInstinct(A, "i1", true);
    expect(Object.fromEntries(new URL(onlyCall()[0]).searchParams)).toEqual({ hard: "true" });
  });

  it("deleteInstinct：id 编码", async () => {
    reply({ ok: true });
    await deleteInstinct(A, "i/1");
    expect(onlyCall()[0].startsWith(`${R}/i%2F1?`)).toBe(true);
  });

  it("deleteInstinct：ok=false 响应透传", async () => {
    reply({ ok: false });
    await expect(deleteInstinct(A, "i1")).resolves.toEqual({ ok: false });
  });
});

describe("conflicts（冲突裁决）", () => {
  it("listConflicts：GET conflicts，空数组透传", async () => {
    reply([]);
    await expect(listConflicts(A)).resolves.toEqual([]);
    expectGet(`${R}/conflicts`);
  });

  it("listConflicts：冲突对透传", async () => {
    const pairs = [{ a: INSTINCT, b: { ...INSTINCT, id: "i2" }, trigger_overlap: 0.8 }];
    reply(pairs);
    await expect(listConflicts(A)).resolves.toEqual(pairs);
  });

  it("freezeConflict：POST body {ids}", async () => {
    reply({ ok: true, frozen: 2 });
    await expect(freezeConflict(A, ["i1", "i2"])).resolves.toEqual({ ok: true, frozen: 2 });
    expectWrite("POST", `/agents/${A}/instincts/conflicts/freeze`, { ids: ["i1", "i2"] });
  });

  it("freezeConflict：空数组原样发送", async () => {
    reply({ ok: true, frozen: 0 });
    await freezeConflict(A, []);
    expectWrite("POST", `/agents/${A}/instincts/conflicts/freeze`, { ids: [] });
  });

  it("resolveConflict：POST body {keep_id, drop_id}", async () => {
    reply({ ok: true });
    await resolveConflict(A, "i1", "i2");
    expectWrite("POST", `/agents/${A}/instincts/conflicts/resolve`, { keep_id: "i1", drop_id: "i2" });
  });
});

describe("evolve（沉淀成专属技能草稿）", () => {
  it("listEvolveClusters：GET evolve/clusters", async () => {
    const clusters: EvolveCluster[] = [{ scope: "project", project_slug: "ginno", domain: "git", count: 4 }];
    reply(clusters);
    await expect(listEvolveClusters(A)).resolves.toEqual(clusters);
    expectGet(`${R}/evolve/clusters`);
  });

  it("runEvolve：body 只含 scope/project_slug/domain（count 不发）", async () => {
    reply({ ok: true, skill: "git-discipline", draft: true });
    const cluster: EvolveCluster = { scope: "project", project_slug: "ginno", domain: "git", count: 4 };
    await expect(runEvolve(A, cluster)).resolves.toEqual({ ok: true, skill: "git-discipline", draft: true });
    expectWrite("POST", `/agents/${A}/instincts/evolve`, { scope: "project", project_slug: "ginno", domain: "git" });
  });
});

describe("export / import / policy", () => {
  it("exportInstincts：GET export，dump 透传", async () => {
    const dump = { version: 2, agent_id: A, instincts: [INSTINCT] };
    reply(dump);
    await expect(exportInstincts(A)).resolves.toEqual(dump);
    expectGet(`${R}/export`);
  });

  it("importInstincts：缺省执行（preview=false），清单原样作 body", async () => {
    const dump = { instincts: [INSTINCT] };
    const result = { ok: true, added: 1, updated: 0, skipped: 0 };
    reply(result);
    await expect(importInstincts(A, dump)).resolves.toEqual(result);
    expectWrite("POST", `/agents/${A}/instincts/import`, { instincts: [INSTINCT], preview: false });
  });

  it("importInstincts：preview=true 只改标志（预览不落盘由服务端保证）", async () => {
    const preview = { ok: true, preview: true, would_add: 2, would_update: 0, would_skip: 0, rebuilt_ids: [] };
    reply(preview);
    await expect(importInstincts(A, { instincts: [INSTINCT] }, true)).resolves.toEqual(preview);
    expectWrite("POST", `/agents/${A}/instincts/import`, { instincts: [INSTINCT], preview: true });
  });

  it("importInstincts：空清单原样发送", async () => {
    reply({ ok: true, added: 0, updated: 0, skipped: 0 });
    await importInstincts(A, { instincts: [] });
    expectWrite("POST", `/agents/${A}/instincts/import`, { instincts: [], preview: false });
  });

  it("getInstinctPolicy：GET policy", async () => {
    const policy = { agent_id: A, learn: true, apply: false };
    reply(policy);
    await expect(getInstinctPolicy(A)).resolves.toEqual(policy);
    expectGet(`${R}/policy`);
  });

  it("updateInstinctPolicy：PUT policy，只发改动的那一个键（部分更新）", async () => {
    const saved = { agent_id: A, learn: false, apply: true };
    reply(saved);
    await expect(updateInstinctPolicy(A, { learn: false })).resolves.toEqual(saved);
    expectWrite("PUT", `/agents/${A}/instincts/policy`, { learn: false });
  });
});

describe("深链与默认选人（纯函数）", () => {
  it("instinctsHref：/instincts?agent_id= 编码", () => {
    expect(instinctsHref("dev")).toBe("/instincts?agent_id=dev");
    expect(instinctsHref("a b")).toBe("/instincts?agent_id=a%20b");
  });

  it("pickDefaultAgentId：取第一个未归档的；全归档/空 → 空串（不猜默认人）", () => {
    expect(pickDefaultAgentId([{ id: "a" }, { id: "b" }])).toBe("a");
    expect(pickDefaultAgentId([{ id: "a", archived_at: "2026-12-18" }, { id: "b" }])).toBe("b");
    expect(pickDefaultAgentId([{ id: "a", archived_at: "2026-12-18" }])).toBe("");
    expect(pickDefaultAgentId([])).toBe("");
  });
});

describe("错误传播", () => {
  it("fetch 网络异常 → Promise reject", async () => {
    fetchMock.mockRejectedValue(new Error("sidecar unreachable"));
    await expect(listInstincts(A)).rejects.toThrow("sidecar unreachable");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("跨人 ID → 服务端 404，错误体 code 经 cause 透出", async () => {
    fetchMock.mockResolvedValue({
      status: 404,
      ok: false,
      json: async () => ({ detail: { code: "INSTINCT_NOT_FOUND", message: "instinct not found" } }),
    });
    const err = await updateInstinct(A, "others", BODY).catch((e: unknown) => e as Error);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toBe("instinct not found");
    expect((err as { cause?: { code?: string } }).cause?.code).toBe("INSTINCT_NOT_FOUND");
  });

  it("响应 body 非法 JSON → r.json() 异常传播", async () => {
    fetchMock.mockResolvedValue({
      json: async () => {
        throw new SyntaxError("Unexpected end of JSON input");
      },
    });
    await expect(getObserverState(A)).rejects.toThrow("Unexpected end of JSON input");
  });
});

describe("旧库待认领（P12-07）", () => {
  const RULE = {
    ref: "global/active/old.yaml", location: "in-place", parseable: true, id: "old",
    trigger: "清理 build 目录时", behavior: "直接删", confidence: 0.9, domain: "tool-usage",
    scope: "global", project_slug: "", source: "manual", legacy_status: "active",
    evidence_count: 0, trust: "unknown" as const, suggested_agent_id: "",
    attribution: "no-session-evidence", claim: null,
  };
  const OVERVIEW = {
    agent_id: A,
    inventory: { rules: 1, pending: 1, claimed: 0, observations: 3, frozen: false, disabled: true },
    rules: [RULE],
  };

  it("getLegacyRules：GET legacy（按条预览不落盘）；refs 逗号拼接并编码", async () => {
    reply(OVERVIEW);
    await expect(getLegacyRules(A)).resolves.toEqual(OVERVIEW);
    expectGet(`${R}/legacy`);
    fetchMock.mockClear();
    reply({ ...OVERVIEW, rules: [] });
    await getLegacyRules("a b", ["global/active/x.yaml", "projects/p/active/y.yaml"]);
    const [url, init] = onlyCall();
    expect(url).toBe(`${API}/agents/a%20b/instincts/legacy?refs=${encodeURIComponent("global/active/x.yaml,projects/p/active/y.yaml")}`);
    expect(init.method ?? "GET").toBe("GET");
  });

  it("claimLegacyRules：POST 到**目标**智能体的 legacy/claim，body 只有 refs（目标在路径，不在 body）", async () => {
    const out = { ok: true, agent_id: "beta", claimed: 1, already: 0,
      items: [{ ref: RULE.ref, status: "claimed", agent_id: "beta", instinct_id: "old" }] };
    reply(out);
    // 页面当前是 dev，但认领目标指定为 beta → 请求打到 beta
    await expect(claimLegacyRules("beta", [RULE.ref])).resolves.toEqual(out);
    expectWrite("POST", `/agents/beta/instincts/legacy/claim`, { refs: [RULE.ref] });
  });

  it("claimLegacyRules：refs 为空也原样发送（服务端 422，不在客户端猜）", async () => {
    reply({ ok: false });
    await claimLegacyRules(A, []);
    expectWrite("POST", `/agents/${A}/instincts/legacy/claim`, { refs: [] });
  });

  it("已认领 / 别人认领 → 服务端 409，错误体 code 透出，页面据此提示", async () => {
    fetchMock.mockResolvedValue({
      status: 409, ok: false,
      json: async () => ({ detail: { code: "LEGACY_ALREADY_CLAIMED", message: "already claimed by 'alpha'", retryable: false } }),
    });
    const err = await claimLegacyRules(A, [RULE.ref]).catch((e: unknown) => e as Error);
    expect((err as { cause?: { code?: string } }).cause?.code).toBe("LEGACY_ALREADY_CLAIMED");
  });
});

describe("技能草稿审核（P12-06）", () => {
  it("listSkillDrafts：GET skills/drafts（只取本人）", async () => {
    const drafts = [{ agent_id: A, name: "instincts-workflow-p1", state: "draft", draft: true, installed: false, source_ids: ["a", "b", "c"] }];
    reply(drafts);
    await expect(listSkillDrafts(A)).resolves.toEqual(drafts);
    expectGet(`${R}/skills/drafts`);
  });

  it("reviewSkillDraft：POST skills/drafts/<name>/review，approve 为严格布尔，name 路径编码", async () => {
    reply({ ok: true, name: "s/1", state: "approved", installed: true, path: "/x/SKILL.md" });
    await reviewSkillDraft(A, "s/1", true);
    expectWrite("POST", `/agents/${A}/instincts/skills/drafts/s%2F1/review`, { approve: true });
    fetchMock.mockClear();
    reply({ ok: true, name: "s", state: "rejected", installed: false });
    await reviewSkillDraft(A, "s", false);
    expectWrite("POST", `/agents/${A}/instincts/skills/drafts/s/review`, { approve: false });
  });
});
