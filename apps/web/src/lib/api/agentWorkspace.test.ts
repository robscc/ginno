import { afterEach, describe, expect, it, vi } from "vitest";
import * as agents from "./models";
import * as teams from "./sessions";
import * as memory from "./agentMemory";
import * as tasks from "../taskCenter";
import type { AgentConfig } from "../types";
import { buildSavePayload, effectiveLabel, groupBlocks, identityDraftOf, revisionDiff } from "../agents/agentDirectory";
import { refBound } from "./agentSkills";
import { BASE } from "./core";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));
afterEach(() => vi.unstubAllGlobals());

function mockHttp(body: unknown = { ok: true }, status = 200) {
  const fetcher = vi.fn(async (_url: string, _opts?: RequestInit) =>
    new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fetcher);
  return () => fetcher.mock.calls.map(([url, init]) => [
    init?.method ?? "GET", url.slice(BASE.length), init?.body ? JSON.parse(String(init.body)) : null,
  ]);
}

describe("智能体配置请求", () => {
  it("排序、默认人和归档替代人独立操作", async () => {
    const calls = mockHttp();
    await agents.listAgents({ includeArchived: true });
    await agents.getDefaultAgent();
    await agents.setDefaultAgent("dev");
    await agents.getAgentImpact("dev");
    await agents.archiveAgent("dev", "writer");
    await agents.restoreAgent("dev");
    await agents.archiveAgent("writer");
    expect(calls()).toEqual([
      ["GET", "/agents?include_archived=true", null], ["GET", "/agents/default", null],
      ["POST", "/agents/dev/default", {}], ["GET", "/agents/dev/impact", null],
      ["POST", "/agents/dev/archive", { new_default_id: "writer" }],
      ["POST", "/agents/dev/restore", {}], ["POST", "/agents/writer/archive", { new_default_id: null }],
    ]);
  });
  it("草稿不创建角色，复制只带所选字段，父模型与类型名安全编码", async () => {
    const calls = mockHttp();
    await agents.generateAgentDraft("写作");
    await agents.cloneAgent("dev", { name: "副本", copy_subagent_models: true });
    await agents.getAgentSubagentModels("dev");
    await agents.getAgentSubagentModels("dev", { provider: "a&b", model: "v/2" });
    await agents.getSubagentTypeImpact("a/b");
    expect(calls()).toEqual([
      ["POST", "/agents/draft", { description: "写作" }],
      ["POST", "/agents/dev/clone", { name: "副本", copy_subagent_models: true }],
      ["GET", "/agents/dev/subagent-models", null],
      ["GET", "/agents/dev/subagent-models?parent_provider=a%26b&parent_model=v%2F2", null],
      ["GET", "/subagent_types/a%2Fb/impact", null],
    ]);
  });
  it("冲突、空响应和旧版错误对象不会显示保存成功", async () => {
    mockHttp({ detail: { code: "conflict", message: "reload" } }, 409);
    expect(await agents.archiveAgent("dev")).toMatchObject({ ok: false, code: "conflict", error: "reload" });
    mockHttp({ error: "invalid" }, 422);
    expect(await agents.setDefaultAgent("dev")).toMatchObject({ ok: false, error: "invalid" });
    mockHttp(null, 502);
    expect(await agents.restoreAgent("dev")).toMatchObject({ ok: false, status: 502 });
    vi.stubGlobal("fetch", async () => new Response("bad gateway", { status: 503 }));
    expect(await agents.restoreAgent("dev")).toMatchObject({ ok: false, status: 503 });
    mockHttp({ ok: false, error: "legacy" });
    expect(await agents.archiveAgent("dev")).toMatchObject({ ok: false, error: "legacy" });
    mockHttp({ id: "dev" });
    expect(await agents.restoreAgent("dev")).toMatchObject({ ok: true });
  });
});

describe("团队话题和私有授权", () => {
  it("话题操作显式绑定目标，重试携带请求 ID", async () => {
    const calls = mockHttp();
    const path = "/teams/g%231/topics";
    await teams.listTeamTopics("g#1");
    await teams.createTeamTopic("g#1", "讨论");
    await teams.patchTeamTopic("g#1", "a/b", { mounts: [] });
    await teams.stopTeamTopic("g#1", "a/b");
    await teams.resumeTeamTopic("g#1", "a/b");
    await teams.fetchTopicDeliveries("g#1", "a/b");
    await teams.retryTeamDelivery("g#1", "d/1", "once");
    await teams.deleteTeamTopic("g#1", "a/b");
    expect(calls().map(c => c.slice(0, 2))).toEqual([
      ["GET", path], ["POST", path], ["PATCH", path + "/a%2Fb"], ["POST", path + "/a%2Fb/stop"],
      ["POST", path + "/a%2Fb/resume"], ["GET", path + "/a%2Fb/deliveries"],
      ["POST", "/teams/g%231/deliveries/d%2F1/retry"], ["DELETE", path + "/a%2Fb"],
    ]);
    expect(calls()[2][2]).toEqual({ mounts: [] });
    expect(calls()[6][2]).toEqual({ request_id: "once" });
  });
  it("审核默认写入成员笔记，撤销只清空指定实例", async () => {
    const calls = mockHttp();
    await memory.listTeamMemoryCandidates("a");
    await memory.reviewTeamMemoryCandidates("a", ["1"], "accept");
    await memory.reviewTeamMemoryCandidates("a", ["2"], "reject");
    await memory.listTeamPrivateMemoryGrants("a");
    await memory.setMainPrivateMemory("a", ["allowed"]);
    await memory.setMemberPrivateMemory("a", "b/c", []);
    expect(calls()[1][2]).toEqual({ ids: ["1"], action: "accept", target: "notes", confirm: true });
    expect(calls()[2][2].confirm).toBe(false);
    expect(calls()[4]).toEqual(["PUT", "/teams/a/private-memory", { entries: ["allowed"], confirm: true }]);
    expect(calls()[5]).toEqual(["PUT", "/teams/a/members/b%2Fc/private-memory", { entries: [], confirm: true }]);
  });
  it.each([true, false])("自动应用受写入目标限制，提示随语言切换 %s", zh => {
    const defaults = { ...memory.normalizePolicy(null), capture: "auto" as const, write_target: "review" as const }; // 老智能体的先审策略
    expect(memory.policyWarnings(defaults, zh)).toEqual([]);
    for (const capture of ["off", "auto-save"] as const) {
      const policy = { ...defaults, capture, write_target: "agent" as const, team_private: true, read_private: false };
      const warnings = memory.policyWarnings(policy, zh);
      expect(warnings).toHaveLength(2);
      expect(warnings[1]).toContain(zh ? "团队" : "Team");
    }
    expect(memory.policyWarnings({ ...defaults, capture: "auto-save", write_target: "review" }, zh)[0])
      .toContain(zh ? "不会自动应用" : "nothing is applied");
  });
});

it("任务标签按稳定身份切换筛选，不混淆团队与同 ID 的智能体", () => {
  const group = tasks.taskOriginFilter({ origin_kind: "team", origin_team_id: "x" });
  const row = { origin_kind: "member" as const, origin_agent_id: "x", origin_team_id: "x" };
  const member = tasks.taskOriginFilter(row);
  expect(tasks.taskOriginFilter({})).toEqual({ kind: "category", id: "unknown" });
  expect(tasks.taskOriginFilter({ origin_kind: "system" })).toEqual({ kind: "category", id: "system" });
  expect(tasks.toggleOriginFilter(group, member)).toEqual({ kind: "agent", id: "x" });
  expect(tasks.toggleOriginFilter(member, member)).toBeNull();
  expect(tasks.isTaskOriginActive(row, { status: null, origin: group })).toBe(false);
  expect(tasks.hasAnyFilter({ status: null, origin: member })).toBe(true);
  expect(tasks.hasAnyFilter({ status: null, origin: null })).toBe(false);
  expect(tasks.shortIdOf("abcdefg")).toBe("abcdef");
  expect(tasks.shortIdOf(null)).toBe("");
});

it("区分无来源与异源同名技能，保留未提交草稿的选择", () => {
  const ref = { name: "review", scope: "global" as const, source_id: "" };
  const policy = { mode: "selected" as const, refs: [ref], deny: [] };
  expect(refBound(policy, ref)).toBe(true);
  expect(refBound(policy, { ...ref, source_id: "other" })).toBe(false);
  expect(refBound(policy, { ...ref, scope: "project" })).toBe(false);
});

it("旧版任务缺字段时保持分类筛选和标签可读", () => {
  const tr: tasks.Tr = (k) => k;
  expect(tasks.facetFilter({ filter: "kind", filter_id: "future" })).toBeNull();
  for (const id of ["team", "member", "agent", "system", "unknown"]) {
    expect(tasks.facetFilter({ filter: "kind", filter_id: id })).toEqual({ kind: "category", id });
  }
  expect(tasks.originLabel({ kind: "team", team_missing: true }, tr).team).toBe("originTeamMissing");
  expect(tasks.originLabel({ kind: "agent", agent_id: "dev", name_duplicate: true }, tr).name).toBe("dev");
  expect(tasks.originLabel({ kind: "agent", agent_archived: true }, tr).note).toBe("originArchived");
  expect(tasks.originLabel({ kind: "member" }, tr).name).toBe("");
  expect(tasks.buildTaskQuery({ status: null, origin: { kind: "team", id: "g" } })).toMatchObject({ teamId: "g" });
});

it("展示角色归档依赖与绑定来源", () => {
  const block = { kind: "schedule", id: "1", name: "日报" };
  expect(groupBlocks([block, { ...block, id: "2" }]).schedule.map(x => x.id)).toEqual(["1", "2"]);
  expect(effectiveLabel({
    type: "researcher", description: "", tools_allow: [], type_model: "", override: null,
    has_parent: true, effective: { source: "parent", model: "M1", provider: "a" }, invalid_reason: "disabled",
  })).toEqual({ key: "parent", model: "M1", provider: "a", invalid: "disabled" });
  const old = { ...identityDraftOf({} as AgentConfig), id: "dev" } as AgentConfig;
  expect(buildSavePayload({ agent: old, identity: { ...identityDraftOf(old), name: "   " }, tools: [],
    connectorsDeny: [], subTypes: null, subDraft: {} })).toMatchObject({ name: "dev", expected_revision: 0 });
  expect(revisionDiff({ description: null, expected_revision: 0 }, old)).toEqual([]);
});

it("服务端拒绝策略但未给理由时返回错误，非法策略值保持默认", async () => {
  const policy = memory.normalizePolicy({ capture: "auto-save", write_target: "agent" });
  expect(policy.capture).toBe("auto-save");
  expect(policy.write_target).toBe("agent");
  expect(memory.normalizePolicy(JSON.parse('{"write_target":"future","capture":"bad"}'))).toEqual(memory.normalizePolicy());
  mockHttp({ ok: false });
  await expect(memory.saveMemoryPolicy("dev", policy)).rejects.toThrow("save rejected");
});
