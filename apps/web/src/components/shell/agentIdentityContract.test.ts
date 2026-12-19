/* 个人会话身份固定的前端契约（agent 方案 P03-01，源码断言——node 无 DOM，照
 * AgentChips.test.tsx 范式）。渲染真实性由 packaged UI e2e
 * （test_packaged_ui_agent_identity.py）覆盖。 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
const CHAT = read("../chat/ChatStream.tsx");
const SEND = read("../chat/stream/useComposerSend.ts");
const STORE = read("../../lib/store.tsx");
const USE_SESSIONS = read("../../lib/store/useSessions.ts");
const SHELL = read("./AppShell.tsx");
const HEADER = read("./SidebarHeader.tsx");
const FOOTER = read("./SidebarFooter.tsx");

describe("身份固定：换绑通道从前端整体移除（P03-01）", () => {
  it("store 不再暴露 setSessionAgent，发送链不再 PATCH agent_id", () => {
    for (const [name, src] of Object.entries({ CHAT, SEND, STORE, USE_SESSIONS })) {
      expect(src, name).not.toContain("setSessionAgent");
    }
    expect(SEND).not.toMatch(/patchSession\([^)]*agent_id/);
  });
  it("「切换预告条」已移除；会话内 chips 只读", () => {
    expect(CHAT).not.toContain("agentChips.switchPrefix");
    expect(CHAT).not.toMatch(/\{switchTarget &&/);
  });
});

describe("双入口与分组（P01）", () => {
  it("侧栏顶部「智能体｜团队」同级入口；团队保留原 /team 路由", () => {
    expect(HEADER).toContain('role="tablist"');
    expect(HEADER).toMatch(/href=\{teamHref\}/);
    expect(SHELL).toContain('teamHref="/team"');
    expect(SHELL).toContain("resolveInitialGroupView(readStoredGroupView()");
  });
  it("集成回归：团队入口只有一个（顶部页签），页脚不再重复挂 /team；徽标随页签", () => {
    // 两个 a[href="/team"] 会让入口、可访问名称与 e2e 选择器重复（集成打包 UI 实测翻车）
    expect(FOOTER).not.toContain('href="/team"');
    expect(SHELL.match(/a\[href=\"\/team\"\]|href="\/team"/g)?.length ?? 0).toBeLessThanOrEqual(1);
    expect(HEADER).toContain("teamBadge && teamBadge.needs > 0");
    expect(SHELL).toContain("const teamBadge = useTeamBadge()");
  });
  it("视图切换含 agent/time/project 三项", () => {
    expect(HEADER).toContain('(["agent", "time", "project"] as const).map');
  });
  it("本能入口带当前智能体；团队空间不带（先选成员）", () => {
    expect(FOOTER).toContain("instinctsHref({ agentId: instinctAgentId, onTeam })");
    expect(SHELL).toContain("instinctAgentId={session ? (session.agent_id ?? null) : (g.draftAgentId ?? g.defaultAgentId)}");
  });
});
