/**
 * api/agentSkills.ts（智能体技能面板 API 客户端）单元测试（P05 独立技能）。
 *
 * 打桩 globalThis.fetch，真实走 ./core 的 json / jsonStrict（读改写型调用方
 * 必须用严格版：非 2xx 直接抛，绝不把错误体当视图写回面板）。
 *
 * 钉住的契约：
 * - GET 视图按 agentId 取，404（未知角色）抛错而不是返回空视图；
 * - PUT 策略**只发** {policy}（整字段替换 skill_policy，不碰角色其余字段）；
 * - 发布必须显式 confirm=true，重名冲突的 {ok:false,error:"conflict"} 原样回传；
 * - 技能名作为路径段做 encodeURIComponent。
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import { BASE } from "./core";
import {
  createAgentSkill,
  refBound,
  deleteAgentSkill,
  getAgentSkills,
  previewAgentSkillPublish,
  publishAgentSkill,
  putAgentSkillsPolicy,
  type AgentSkillsView,
  type SkillPolicy,
} from "./agentSkills";

const API = `${BASE}/agents`;
const LOCALE_HEADER = { "X-Ginno-Language": "zh-CN" };
const WRITE_HEADERS = { ...LOCALE_HEADER, "Content-Type": "application/json" };

const POLICY: SkillPolicy = {
  mode: "selected",
  refs: [{ scope: "global", source_id: "local", name: "review" }],
  deny: ["k"],
};

const VIEW: AgentSkillsView = {
  agent: { id: "dev", name: "Dev", revision: 0, tools_allow: ["*"] },
  policy: POLICY,
  items: [],
  stale_refs: [],
  exclusive: [],
  exclusive_dir: "/tmp/agents/dev/skills",
  loaded: { visible: ["review"], optional: ["review"], exempt: [], hidden: { k: "agent_deny" } },
};

function stubFetch(status: number, body: unknown) {
  const fn = vi.fn(async (_input: string | URL | Request, _init?: RequestInit) => ({
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  }));
  vi.stubGlobal("fetch", fn);
  return fn;
}

/** 取第 n 次调用的 [url 字符串, init]（init 缺省为 {}，便于断言 method/body）。 */
function call(calls: unknown[][], n = 0): [string, RequestInit] {
  const [url, init] = calls[n] as [string | URL, RequestInit | undefined];
  return [String(url), init ?? {}];
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("getAgentSkills", () => {
  it("按 agentId 取视图，project_slug 可选", async () => {
    const fetchMock = stubFetch(200, VIEW);
    const v = await getAgentSkills("dev", "repo-a");
    expect(v).toEqual(VIEW);
    const [url, init] = call(fetchMock.mock.calls);
    expect(url).toBe(`${API}/dev/skills?project_slug=repo-a`);
    expect(init.headers).toEqual(LOCALE_HEADER);
  });

  it("未知角色 404：严格版抛错，不把错误体当视图返回", async () => {
    stubFetch(404, { detail: { ok: false, error: "unknown agent" } });
    // 错误体是 FastAPI 的 {detail:{ok,error}}，core 只取 detail.message → 退化成 HTTP 404；
    // 关键是「抛」而不是把错误体当视图返回。
    await expect(getAgentSkills("nope")).rejects.toThrow(/404/);
  });

  it("技能名/角色 id 作为路径段转义", async () => {
    const fetchMock = stubFetch(200, VIEW);
    await getAgentSkills("a/b");
    expect(call(fetchMock.mock.calls)[0]).toBe(`${API}/a%2Fb/skills`);
  });
});

describe("putAgentSkillsPolicy", () => {
  it("PUT 只发 {policy} 整字段；成功回传服务端视图", async () => {
    const fetchMock = stubFetch(200, { ok: true, policy: POLICY, view: VIEW });
    const r = await putAgentSkillsPolicy("dev", POLICY);
    expect(r.ok).toBe(true);
    if (r.ok) expect(r.view).toEqual(VIEW);
    const [url, init] = call(fetchMock.mock.calls);
    expect(url).toBe(`${API}/dev/skills`);
    expect(init.method).toBe("PUT");
    expect(init.headers).toEqual(WRITE_HEADERS);
    expect(JSON.parse(String(init.body))).toEqual({ policy: POLICY });
  });

  it("校验失败走 200 + {ok:false,error}，原样回传给面板", async () => {
    stubFetch(200, { ok: false, error: "skill_policy.mode must be one of" });
    const r = await putAgentSkillsPolicy("dev", { mode: "none", refs: [], deny: [] });
    expect(r).toEqual({ ok: false, error: "skill_policy.mode must be one of" });
  });
});

describe("exclusive skills", () => {
  it("create POST {name, body}；delete 走 DELETE 且名转义", async () => {
    const fetchMock = stubFetch(200, { ok: true });
    await createAgentSkill("dev", { name: "mine", body: "---\nname: mine\n---\n" });
    const c1 = call(fetchMock.mock.calls);
    expect(c1[0]).toBe(`${API}/dev/skills/exclusive`);
    expect(JSON.parse(String(c1[1].body))).toEqual({ name: "mine", body: "---\nname: mine\n---\n" });

    await deleteAgentSkill("dev", "my skill");
    const c2 = call(fetchMock.mock.calls, 1);
    expect(c2[0]).toBe(`${API}/dev/skills/exclusive/my%20skill`);
    expect(c2[1].method).toBe("DELETE");
  });
});

describe("publish", () => {
  it("预览是独立的一步（不写库），确认发布才发 confirm=true", async () => {
    const preview = {
      source: { scope: "agent", source_id: "dev", name: "mine", description: "", digest: "d", origin: "exclusive" },
      target: { scope: "global", source_id: "local", name: "mine", path: "/x", copy: "" },
      tree: { files: ["SKILL.md"], file_count: 1, bytes: 10, digest: "d" },
      sensitive: [],
      conflict: null,
      affected_agents: [],
    };
    const fetchMock = stubFetch(200, { ok: true, preview });
    const p = await previewAgentSkillPublish("dev", "mine");
    expect(p.ok && p.preview?.conflict).toBeNull();
    const c1 = call(fetchMock.mock.calls);
    expect(c1[0]).toBe(`${API}/dev/skills/exclusive/mine/publish/preview`);
    expect(c1[1].body).toBeUndefined();

    const fetchConfirm = stubFetch(200, { ok: true, name: "mine", path: "/x", overwrote: false, backup: null });
    await publishAgentSkill("dev", "mine", { confirm: true, overwrite: false });
    const c2 = call(fetchConfirm.mock.calls);
    expect(c2[0]).toBe(`${API}/dev/skills/exclusive/mine/publish`);
    expect(JSON.parse(String(c2[1].body))).toEqual({ confirm: true, overwrite: false });
  });

  it("重名冲突：{ok:false,error:'conflict'} 原样回传（面板据此显示未覆盖）", async () => {
    stubFetch(200, { ok: false, error: "conflict", conflict: { name: "mine" } });
    const r = await publishAgentSkill("dev", "mine", { confirm: true, overwrite: false });
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.error).toBe("conflict");
  });
});


describe("refBound：面板勾选态读本地草稿", () => {
  const item = { name: "K", scope: "global" as const, source_id: "local" };
  const policy: SkillPolicy = { mode: "selected", refs: [{ scope: "global", source_id: "local", name: "K" }], deny: [] };

  it("精确绑定（scope + source_id + name）才算选中；同名其它来源不算", () => {
    expect(refBound(policy, item)).toBe(true);
    expect(refBound(policy, { ...item, scope: "project", source_id: "repo" })).toBe(false);
    expect(refBound({ ...policy, refs: [{ scope: "global", source_id: "local", name: "L" }] }, item)).toBe(false);
  });

  it("取消勾选（草稿里移除）后为未选中——服务端 item.selected 仍为 true 也不影响", () => {
    const draft: SkillPolicy = { ...policy, refs: [] };
    expect(refBound(draft, { ...item, selected: true } as typeof item)).toBe(false);
  });
});

describe("V6 多窗口写入", () => {
  it("保留 revision 0 和冲突信息，旧草稿不被自动重试", async () => {
    const conflict = { ok: false, code: "AGENT_REVISION_CONFLICT", current_revision: 1, error: "changed" };
    const request = stubFetch(409, conflict);
    expect(await putAgentSkillsPolicy("dev", POLICY, 0)).toEqual(conflict);
    expect(request).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(call(request.mock.calls)[1].body))).toEqual({ policy: POLICY, expected_revision: 0 });
  });

  it("编辑原文、删除和发布传入各自的版本", async () => {
    const conflict = { ok: false, code: "SKILL_REVISION_CONFLICT", error: "changed" };
    const request = stubFetch(409, conflict);
    const edit = { name: "mine", body: "---\r\nname: mine\r\n---\r\nbody  ", expected_revision: "old" };
    expect(await createAgentSkill("dev", edit)).toEqual(conflict);
    expect(JSON.parse(String(call(request.mock.calls)[1].body))).toEqual(edit);
    expect(await deleteAgentSkill("dev", "mine", "old")).toEqual(conflict);
    expect(call(request.mock.calls, 1)[0]).toBe(`${API}/dev/skills/exclusive/mine?expected_revision=old`);
    const publish = { confirm: true, overwrite: true, expected_revision: "old", expected_tree: "tree", expected_target: "dest" };
    expect(await publishAgentSkill("dev", "mine", publish)).toEqual(conflict);
    expect(JSON.parse(String(call(request.mock.calls, 2)[1].body))).toEqual(publish);
  });
});
