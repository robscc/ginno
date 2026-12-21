/**
 * AgentHome 接线冒烟（node 环境，静态渲染）——agent 方案 v1.3 P02-04。
 *
 * 集成前 AgentHome 是孤儿组件（设置页只写 localStorage 意图，无人读取）。本测试钉住
 * 接线契约：
 *  1. HomeView 收到 agentHome 时渲染首页槽位、隐藏通用问候区；未收到时保持原落地页；
 *  2. AgentHome 的「开始对话」与快捷任务是两个不同动作（快捷任务按钮带 data-quick-key）；
 *  3. 身份失效（角色不存在）时只给提示，不静默换成默认人。
 * 点击交互（预填草稿 / 回到 composer / 不建会话）交给 packaged UI e2e。
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { ReactNode } from "react";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
  useRouter: () => ({ push: () => {} }),
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => {} }) }));

let store: unknown = { agents: [], sessions: [], setActiveSession: () => {} };
vi.mock("@/lib/store", () => ({ useGinno: () => store }));

import { HomeView } from "@/components/chat/stream/HomeView";
import AgentHome from "@/components/settings/agents/AgentHome";

const noop = () => {};

function homeProps(agentHome?: ReactNode) {
  return {
    agents: [],
    target: null,
    agentChips: null,
    composer: null,
    showFirstRun: false,
    firstRunBusy: false,
    onMountFolder: noop,
    onAsk: noop,
    onWorkflow: noop,
    onDismiss: noop,
    onChipFill: noop,
    agentHome,
  };
}

describe("HomeView × AgentHome 接线", () => {
  it("有 agentHome：渲染槽位，不出现通用问候 / 标语", () => {
    const html = renderToStaticMarkup(<HomeView {...homeProps(<p data-probe>HOME</p>)} />);
    expect(html).toContain("data-agent-home-slot");
    expect(html).toContain("data-probe");
    expect(html).not.toContain("home.tagline");
  });

  it("无 agentHome：保持原落地页（标语仍在，无首页槽位）", () => {
    const html = renderToStaticMarkup(<HomeView {...homeProps()} />);
    expect(html).toContain("home.tagline");
    expect(html).not.toContain("data-agent-home-slot");
  });
});

describe("AgentHome 渲染契约", () => {
  beforeEach(() => {
    store = {
      agents: [
        {
          id: "research",
          name: "研究员",
          description: "资料研究",
          icon: "bot",
          color: "#7c3aed",
          subagent_models: {},
        },
      ],
      sessions: [
        { id: "s1", agent_id: "research", title: "竞品评审", updated: 20, type: "main" },
        { id: "s2", agent_id: "writer", title: "别人的", updated: 30, type: "main" },
      ],
      setActiveSession: noop,
    };
  });

  it("职责 / 快捷任务 / 本人最近工作都在；快捷任务与开始对话是不同按钮", () => {
    const html = renderToStaticMarkup(<AgentHome agentId="research" onNew={noop} />);
    expect(html).toContain('data-agent-home="research"');
    expect(html).toContain("资料研究");
    expect(html).toContain("竞品评审");
    expect(html).not.toContain("别人的");
    expect(html.match(/data-quick-key="/g)?.length).toBe(3);
  });

  it("字号与侧栏会话行同档（body 13px），头像与按钮不超过 32px（2026-12-22 字体方案）", () => {
    const html = renderToStaticMarkup(<AgentHome agentId="research" onNew={noop} />);
    // 标题 / 描述 / 区块标题 / 列表项都走 body 档，不再出现 text-xl / text-sm 正文。
    expect(html).toContain('truncate text-body font-semibold text-txt');
    expect(html).not.toMatch(/\btext-xl\b/);
    expect(html).not.toMatch(/<h2[^>]*className="text-sm/);
    expect(html).toContain('min-w-0 flex-1 truncate text-[13px] text-txt');
    // 头像 32px、主按钮走统一控件高度，不与侧栏会话行失衡。
    expect(html).toContain('flex h-8 w-8 shrink-0 items-center justify-center rounded-lg');
    expect(html).toContain('min-h-ui-control shrink-0 rounded-lg bg-violet');
    expect(html).not.toMatch(/\bmin-h-11\b/);
  });

  it("角色不存在 / 已删除：只提示，不回落默认人，不出现快捷任务", () => {
    const html = renderToStaticMarkup(<AgentHome agentId="ghost" onNew={noop} />);
    expect(html).toMatch(/role="status"/);
    expect(html).not.toContain("data-quick-key");
  });
});
