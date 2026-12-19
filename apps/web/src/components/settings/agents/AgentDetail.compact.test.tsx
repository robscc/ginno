/**
 * AgentDetail 紧凑尺寸与保存反馈契约（node 环境，静态渲染；交互/像素由
 * tests/e2e/test_packaged_ui_settings_compact.py 在 Chromium 里实测）。
 *
 * 钉住 ui-style「设置和弹窗」一节：
 *  1. 详情头按钮 / 页签 / 保存栏用尺寸令牌而不是写死 44/56px；
 *  2. 保存栏带 data-agent-save-bar；成功反馈 role=status、失败反馈 role=alert
 *     （读屏可感知），失败文案不被「未保存」盖掉；
 *  3. 干净且无反馈时不渲染保存栏。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({ useTranslations: () => (k: string) => k }));
vi.mock("@/lib/store", () => ({ useGinno: () => ({ providers: {} }) }));
import type { AgentConfig } from "@/lib/types";
import { AgentDetail } from "./AgentDetail";

const agent = { id: "dev", name: "Dev", description: "d", icon: "bot", color: "violet", tools_allow: [] } as unknown as AgentConfig;
const Panel = () => null;
const base = {
  agent, tab: "identity" as const, onTab: () => {},
  identity: { name: "Dev", description: "d", icon: "bot", color: "violet", system_prompt: "", provider: "", model: "", thinking_effort: "" } as never,
  onIdentity: () => {}, tools: [], onTools: () => {}, deny: [], onDeny: () => {},
  sub: { types: [], draft: {} } as never, onSub: () => {},
  skillsPanel: Panel, memoryPanel: Panel, instinctsPanel: Panel,
  subTypes: [], onSubTypeUpdated: () => {},
  onSave: () => {}, onDiscard: () => {}, onStartChat: () => {}, onOpenHome: () => {},
  onOpenSession: () => {}, onSetDefault: () => {}, onClone: () => {}, onArchive: () => {}, onRestore: () => {},
  archived: false,
};

describe("AgentDetail 紧凑尺寸与保存反馈", () => {
  it("头部按钮、页签、保存栏走尺寸令牌（无写死的 44/56px）", () => {
    const html = renderToStaticMarkup(<AgentDetail {...base} dirty={true} busy={false} feedback={null} />);
    expect(html).toContain("var(--ui-control-h)");
    expect(html).toContain("var(--ui-action-h)");
    expect(html).toContain("var(--ui-save-h,48px)");
    expect(html).toContain("data-agent-save-bar");
    expect(html).not.toMatch(/min-h-11|min-h-14/);
    // 页签与面板共用 12px 上下文留白
    expect(html).toContain("var(--ui-panel-pad)");
  });

  it("干净且无反馈：不渲染保存栏", () => {
    const html = renderToStaticMarkup(<AgentDetail {...base} dirty={false} busy={false} feedback={null} />);
    expect(html).not.toContain("data-agent-save-bar");
  });

  it("保存失败：role=alert + 红色 + 错误文案优先于「未保存」", () => {
    const html = renderToStaticMarkup(
      <AgentDetail {...base} dirty={true} busy={false} feedback={{ text: "Save failed: offline", ok: false }} />,
    );
    expect(html).toContain('role="alert"');
    expect(html).toContain("data-agent-feedback=\"error\"");
    expect(html).toContain("Save failed: offline");
    expect(html).not.toContain("identity.dirty");
  });

  it("保存成功：role=status + 成功文案，放弃按钮禁用", () => {
    const html = renderToStaticMarkup(
      <AgentDetail {...base} dirty={false} busy={false} feedback={{ text: "Saved · 10:00", ok: true }} />,
    );
    expect(html).toContain('role="status"');
    expect(html).toContain("data-agent-feedback=\"ok\"");
    expect(html).toContain("Saved · 10:00");
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>identity\.discard/);
  });
});
