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

import { parseSharedCopies } from "./AgentMemoryPanel";

describe("parseSharedCopies（P06-02 私有原件 / 全局副本分区）", () => {
  const md = [
    "# Global",
    "手写的一行，不属于任何智能体",
    "<!-- shared from agent:dev entry:e1 rev:3 -->",
    "dev 的第一条",
    "",
    "<!-- shared from agent:research entry:r1 rev:1 -->",
    "research 的条目",
    "<!-- shared from agent:dev entry:e2 rev:1 -->",
    "dev 的第二条",
  ].join("\n");

  it("只归属到指定智能体，正文取到下一个标记行为止，保留版本号", () => {
    expect(parseSharedCopies(md, "dev")).toEqual([
      { agentId: "dev", entryId: "e1", revision: 3, text: "dev 的第一条" },
      { agentId: "dev", entryId: "e2", revision: 1, text: "dev 的第二条" },
    ]);
    expect(parseSharedCopies(md, "research")).toEqual([
      { agentId: "research", entryId: "r1", revision: 1, text: "research 的条目" },
    ]);
  });

  it("别的智能体的副本与手写内容不泄露；空文件 / 无匹配为空数组；同条目去重", () => {
    expect(parseSharedCopies("", "dev")).toEqual([]);
    expect(parseSharedCopies("<!-- shared from agent:dev entry:e1 rev:1 -->\nA\n<!-- shared from agent:dev entry:e1 rev:1 -->\nA\n", "dev")).toHaveLength(1);
    const dev = parseSharedCopies(md, "dev").map((c) => c.text).join("|");
    expect(dev).not.toContain("research");
    expect(dev).not.toContain("手写");
  });
});
