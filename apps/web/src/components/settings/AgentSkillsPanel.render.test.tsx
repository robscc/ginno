/**
 * AgentSkillsPanel 初始渲染冒烟（node 环境，无 DOM）：react-dom/server 渲染
 * 「加载中」态——验证加载与零项空态分开（加载中不出现任何空态/保存按钮）、
 * 验收选择器齐全、可访问名称就位。
 *
 * 交互态（三种模式、勾选、重绑、发布预览/确认/重名）依赖 useEffect + DOM 事件，
 * node 环境跑不了，按仓库分工交给 packaged UI e2e
 * （packages/runtime/tests/e2e/test_packaged_ui_agent_skills.py）。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({
  useLocale: () => "zh-CN",
  useTranslations: () => (k: string) => k,
}));
vi.mock("@/lib/store", () => ({
  useGinno: () => ({ reloadAgents: async () => {}, reloadSkills: async () => {} }),
}));
vi.mock("@/lib/api/agentSkills", () => ({
  getAgentSkills: () => new Promise(() => {}), // 永不 resolve：稳定停在 loading 态
}));

import AgentSkillsPanel from "./AgentSkillsPanel";

describe("AgentSkillsPanel 初始渲染（loading 态）", () => {
  const html = renderToStaticMarkup(<AgentSkillsPanel agentId="dev" />);

  it("验收选择器：容器 / 状态 / 标题", () => {
    expect(html).toContain('data-testid="agent-skills"');
    expect(html).toContain('data-testid="agent-skills-status"');
    expect(html).toContain('id="agent-skills-title"');
    // 可访问名称：section 由标题标注
    expect(html).toMatch(/<section[^>]*aria-labelledby="agent-skills-title"/);
  });

  it("加载中：状态行显示 loading 文案且 aria-busy，不出现保存/空态/模式选择器", () => {
    expect(html).toContain("status.loading");
    expect(html).toContain('aria-busy="true"');
    expect(html).not.toContain('data-testid="agent-skills-save"');
    expect(html).not.toContain('data-testid="agent-skills-mode-inherit"');
    expect(html).not.toContain("empty.");
  });
});
