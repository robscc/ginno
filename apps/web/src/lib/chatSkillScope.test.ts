/**
 * 聊天侧技能作用域（P05 增量）：斜杠菜单 / 搜索 / 工具面板 / 新建草稿的数据路径。
 *
 * 打桩 globalThis.fetch，真实走 api/workspace.ts → core.json：钉住的是**实际
 * 发出的请求**（query 里的 agent_id / session_id / project_slug）与**响应到
 * 面板行的映射**，不是渲染结果（node 环境无 DOM；DOM 交互由
 * packages/runtime/tests/e2e/test_packaged_ui_agent_skills.py 覆盖）。
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import { BASE } from "./api/core";
import { listSkills, sessionSkillsView } from "./api/workspace";
import {
  chatSkillScope,
  chatSkillScopeKey,
  chatSkillsQuery,
  createScopedSkillsLoader,
  skillRowsFromSessionView,
  type SessionSkillsView,
} from "./chatSkillScope";

const K = { name: "K", description: "d-K", trigger: "both", tools: [] as string[] };

function okJson(body: unknown) {
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
}

afterEach(() => vi.unstubAllGlobals());

describe("作用域推导", () => {
  it("已有会话：session_id + 项目来自会话；@提及的角色优先于会话自身角色", () => {
    const s = chatSkillScope({ id: "s1", agent_id: "dev", project_slug: "default" }, "research");
    expect(s).toEqual({ project_slug: "default", agent_id: "research", session_id: "s1" });
    expect(chatSkillScope({ id: "s1", agent_id: "dev" }, null)).toEqual({
      project_slug: "default", agent_id: "dev", session_id: "s1",
    });
  });

  it("新建草稿：没有 session_id；只有 @了角色才带 agent_id", () => {
    expect(chatSkillScope(null, "research")).toEqual({ project_slug: "default", agent_id: "research" });
    expect(chatSkillScope(undefined, null)).toEqual({ project_slug: "default" });
    // 空字符串（UI 的「取消 @」）同样视为无角色
    expect(chatSkillScope(null, "")).toEqual({ project_slug: "default" });
  });

  it("作用域键与 query 稳定且可区分（会话切换 / @角色切换 / 项目切换）", () => {
    const a = chatSkillScope({ id: "s1", agent_id: "dev" }, null);
    const b = chatSkillScope({ id: "s1", agent_id: "dev" }, "research");
    const c = chatSkillScope({ id: "s2", agent_id: "dev" }, null);
    expect(new Set([a, b, c].map(chatSkillScopeKey)).size).toBe(3);
    expect(chatSkillScopeKey(a)).toBe(chatSkillScopeKey({ ...a }));
    expect(chatSkillsQuery(b)).toBe("project_slug=default&agent_id=research&session_id=s1");
  });
});

describe("listSkills 实际请求", () => {
  it("不带作用域 = 全量（设置页）；带 agent/session 时 query 逐项下发", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => okJson([K]));
    vi.stubGlobal("fetch", fetchMock);
    await listSkills("default");
    await listSkills("default", { agent_id: "dev", session_id: "s1" });
    await listSkills("default", { agent_id: null, session_id: null });
    const urls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(urls).toEqual([
      `${BASE}/skills?project_slug=default`,
      `${BASE}/skills?project_slug=default&agent_id=dev&session_id=s1`,
      `${BASE}/skills?project_slug=default`,  // null 不落成 "null"
    ]);
  });
});

describe("迟到响应不串人", () => {
  it("切换作用域后旧请求才回来 → 丢弃；最后一次请求的结果才生效", async () => {
    const pending: Array<(v: typeof K[]) => void> = [];
    const loader = createScopedSkillsLoader(() => new Promise<typeof K[]>((r) => pending.push(r)));
    const first = loader.load(chatSkillScope({ id: "s1", agent_id: "dev" }, null));
    const second = loader.load(chatSkillScope({ id: "s2", agent_id: "research" }, null));
    pending[1]([K]);  // 新作用域先回
    pending[0]([{ ...K, name: "STALE" }]);  // 旧作用域迟到
    expect(await first).toBeNull();
    expect((await second)?.key).toBe(chatSkillScopeKey({ project_slug: "default", agent_id: "research", session_id: "s2" }));
    // 同一作用域连续两次：也只有最后一次生效
    const third = loader.load(chatSkillScope({ id: "s2", agent_id: "research" }, null));
    const fourth = loader.load(chatSkillScope({ id: "s2", agent_id: "research" }, null));
    pending[3]([K]);
    pending[2]([{ ...K, name: "OLDER" }]);
    expect(await third).toBeNull();
    expect(await fourth).toMatchObject({ skills: [K] });
  });

  it("请求失败向上抛（调用方 catch 后保留上次清单，不写入串人的数据）", async () => {
    const loader = createScopedSkillsLoader(async () => { throw new Error("down"); });
    await expect(loader.load(chatSkillScope(null, null))).rejects.toThrow("down");
  });
});

describe("工具面板数据路径（session_view → 行）", () => {
  const view: SessionSkillsView = {
    ok: true,
    scope: { agent_id: "dev", session_id: "s1", project_slug: "default" },
    skills: [K, { ...K, name: "browser", builtin: true }, { ...K, name: "L" }],
    recoverable: [{ skill: { ...K, name: "M" }, reason: "session_disabled" }],
    locked: [{ name: "N", reason: "cap" }, { name: "O", reason: "agent_none" }],
  };

  it("sessionSkillsView 下发 session_id / agent_id / project_slug", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => okJson(view));
    vi.stubGlobal("fetch", fetchMock);
    const got = await sessionSkillsView("s1", { agent_id: "dev", project_slug: "default" });
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      `${BASE}/skills/session_view?session_id=s1&agent_id=dev&project_slug=default`,
    );
    expect(got.recoverable[0].skill.name).toBe("M");
  });

  it("可见项为开、可恢复项为关；被父上限锁住的项不生成行；豁免内置不列出", () => {
    const rows = skillRowsFromSessionView(view);
    expect(rows.map((r) => [r.name, r.on])).toEqual([["K", true], ["L", true], ["M", false]]);
    expect(rows.some((r) => r.name === "N" || r.name === "O" || r.name === "browser")).toBe(false);
  });

  it("空 / 损坏响应 → 空行（不把 undefined 渲染成行）", () => {
    expect(skillRowsFromSessionView(null)).toEqual([]);
    expect(skillRowsFromSessionView({ ...view, skills: undefined, recoverable: undefined } as unknown as SessionSkillsView)).toEqual([]);
  });
});
