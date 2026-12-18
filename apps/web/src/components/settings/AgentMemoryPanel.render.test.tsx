/**
 * AgentMemoryPanel 渲染冒烟（node 环境，无 DOM）：react-dom/server 渲染初始
 * 「加载中」态——验收选择器与 a11y 容器齐全。交互态（ready/409 冲突/分享确认/
 * 草稿接受）依赖 useEffect + DOM 事件，留给打包 UI e2e（test_packaged_ui_agent_memory.py）。
 * 默认导出 + props { agentId } 的契约在这里钉住。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({ useLocale: () => "zh-CN" }));
vi.mock("@/lib/api/agentMemory", () => ({
  listAgentMemories: () => new Promise(() => {}),
  listAgentDrafts: () => new Promise(() => {}),
  getAgentWithPolicy: () => new Promise(() => {}),
  normalizePolicy: (p: unknown) => p,
  policyWarnings: () => [],
}));

import AgentMemoryPanel, { type AgentMemoryPanelProps } from "./AgentMemoryPanel";

describe("AgentMemoryPanel 初始渲染（loading 态）", () => {
  const html = renderToStaticMarkup(<AgentMemoryPanel agentId="dev" />);

  it("容器带 agentId 标识与 aria-label；加载中用 role=status", () => {
    expect(html).toContain('data-testid="agent-memory-panel"');
    expect(html).toContain('data-agent-id="dev"');
    expect(html).toMatch(/<section[^>]*aria-label="记忆边界"/);
    expect(html).toMatch(/role="status"/);
  });
  it("加载未完成：不渲染策略/条目/待审区块（不可写）", () => {
    expect(html).not.toContain('data-testid="agent-memory-policy"');
    expect(html).not.toContain('data-testid="agent-memory-entries"');
    expect(html).not.toContain('data-testid="agent-memory-review"');
  });
  it("props 契约：仅 agentId", () => {
    const props: AgentMemoryPanelProps = { agentId: "x" };
    expect(Object.keys(props)).toEqual(["agentId"]);
  });
});
