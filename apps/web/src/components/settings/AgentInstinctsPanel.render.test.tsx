/**
 * AgentInstinctsPanel / AgentPicker 渲染冒烟（node 环境，react-dom/server）。
 *
 * P12（agent-product-review §8.1）面板契约：默认导出、必填参数为 agentId。
 * 这里钉住静态可达的验收点：
 * - 策略区在加载完成前不出开关（未知状态绝不渲染成「开」）；
 * - 深链指向 `/instincts?agent_id=<当前对象>`，且页面上没有任何会话写入入口；
 * - 内嵌本能页标注当前管理对象（不出现「全库」）；
 * - 选人器：每个智能体一个 data-testid 按钮，不预选、不猜默认人。
 *
 * 交互态（开关乐观更新/失败回滚、选人改 URL）依赖 useEffect + DOM 事件，
 * node 环境跑不了，按仓库分工留给 packaged UI e2e
 * （packages/runtime/tests/e2e/test_packaged_ui_instincts.py）。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, vars?: Record<string, unknown>) =>
    vars ? `${k}:${JSON.stringify(vars)}` : k,
}));
vi.mock("@/lib/runtime", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/runtime")>()),
  // 永不 resolve：稳定停在 loading 态
  getInstinctPolicy: () => new Promise(() => {}),
  updateInstinctPolicy: vi.fn(),
  getObserverState: () => new Promise(() => {}),
}));

import { updateInstinctPolicy } from "@/lib/runtime";
import AgentInstinctsPanel, { saveInstinctToggle } from "./AgentInstinctsPanel";
import { AgentPicker } from "@/components/instincts/AgentPicker";
import type { AgentConfig } from "@/lib/types";

const AGENTS: AgentConfig[] = [
  { id: "dev", name: "Dev Agent", icon: "terminal", color: "blue", system_prompt: "", provider: "custom",
    model: "", tools_allow: ["*"], memory_scope: "agent", status: "idle" },
  { id: "research", name: "Research Agent", icon: "search", color: "orange", system_prompt: "", provider: "custom",
    model: "", tools_allow: ["read_file"], memory_scope: "agent", status: "idle" },
];

describe("AgentInstinctsPanel 初始渲染（loading 态）", () => {
  const html = renderToStaticMarkup(<AgentInstinctsPanel agentId="research" />);

  it("默认导出、props { agentId }：面板容器与策略区带验收 testid", () => {
    expect(html).toContain('data-testid="agent-instincts-panel"');
    expect(html).toContain('data-testid="agent-instincts-policy"');
  });

  it("加载未完成：不渲染 learn/apply 开关（未知状态不当成「开」）", () => {
    expect(html).not.toContain('data-testid="agent-instincts-learn"');
    expect(html).not.toContain('data-testid="agent-instincts-apply"');
    expect(html).not.toMatch(/type="checkbox"/);
  });

  it("内嵌本能页标注当前管理对象，不是全库视图", () => {
    expect(html).toContain('data-testid="instincts-owner"');
    expect(html).toContain("research");
  });

  it("深链指向 /instincts?agent_id=<当前对象>；没有会话写入入口", () => {
    expect(html).toMatch(/href="\/instincts\?agent_id=research"/);
    expect(html).toContain('data-testid="agent-instincts-open-page"');
    // 面板不提供「切换智能体」（宿主决定对象），也没有会话/绑定类按钮
    expect(html).not.toContain('data-testid="instincts-switch-agent"');
  });

  it("agentId 被编码进深链（不产生可注入的属性/路径）", () => {
    const odd = renderToStaticMarkup(<AgentInstinctsPanel agentId={'a"b'} />);
    expect(odd).toContain("href=\"/instincts?agent_id=a%22b\"");
    expect(odd).not.toContain('href="/instincts?agent_id=a"b"');
  });
});

describe("本能独立保存", () => {
  const agentId = "research";
  const update = vi.mocked(updateInstinctPolicy);

  it.each(["learn", "apply"] as const)("%s 只在写入成功后通知原智能体", async key => {
    const onAgentSaved = vi.fn();
    const policy = { agent_id: agentId, learn: true, apply: true, [key]: false };
    update.mockReset().mockResolvedValueOnce(policy);
    const saving = saveInstinctToggle({ agentId, onAgentSaved }, key, false);
    expect(onAgentSaved).not.toHaveBeenCalled();
    await expect(saving).resolves.toEqual(policy);
    expect(update).toHaveBeenCalledWith(agentId, { [key]: false });
    expect(onAgentSaved).toHaveBeenCalledTimes(1);
    expect(onAgentSaved).toHaveBeenCalledWith(agentId);
  });

  it("写入失败保留错误且不通知主表单", async () => {
    const onAgentSaved = vi.fn();
    update.mockReset().mockRejectedValueOnce(new Error("offline"));
    await expect(saveInstinctToggle({ agentId, onAgentSaved }, "apply", true)).rejects.toThrow("offline");
    expect(onAgentSaved).not.toHaveBeenCalled();
  });

  it("归档时不显示编辑深链，也不发写入或保存通知", async () => {
    const props = { agentId, readOnly: true, onAgentSaved: vi.fn() };
    update.mockReset();
    expect(renderToStaticMarkup(<AgentInstinctsPanel {...props} />)).not.toContain("agent-instincts-open-page");
    await saveInstinctToggle(props, "learn", false);
    expect(update).not.toHaveBeenCalled();
    expect(props.onAgentSaved).not.toHaveBeenCalled();
  });
});

describe("AgentPicker（缺身份先选人）", () => {
  const html = renderToStaticMarkup(
    <AgentPicker agents={AGENTS} loading={false} onPick={() => {}} />,
  );

  it("每个智能体一个选择按钮，testid 带 id", () => {
    expect(html).toContain('data-testid="instincts-agent-picker"');
    expect(html).toContain('data-testid="instincts-pick-dev"');
    expect(html).toContain('data-testid="instincts-pick-research"');
  });

  it("不预选、不猜默认人：没有 aria-pressed/selected 的默认项", () => {
    expect(html).not.toMatch(/aria-pressed="true"|aria-selected="true"/);
  });

  it("没有智能体 → 空态文案（不是白屏）", () => {
    const empty = renderToStaticMarkup(
      <AgentPicker agents={[]} loading={false} onPick={() => {}} />,
    );
    expect(empty).toContain("pick.empty");
    expect(empty).not.toContain('data-testid="instincts-pick-');
  });
});
