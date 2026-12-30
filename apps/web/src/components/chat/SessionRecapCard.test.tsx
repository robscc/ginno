import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { SessionRecapState } from "./useSessionRecap";
import { SessionRecapCard } from "./SessionRecapCard";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, params?: Record<string, string>) =>
    params ? `${key}:${Object.values(params).join(",")}` : key,
}));

const base: SessionRecapState = {
  recap: {
    summary: "修复登录重试竞态，准备合并。",
    next_steps: ["补测试", "合并 PR"],
    generated_at: 1767050000,
    trigger: "manual",
  },
  loaded: true,
  loading: false,
  error: null,
  expanded: true,
  dismissedAt: null,
};

const render = (over: Partial<SessionRecapState> = {}) => renderToStaticMarkup(
  <SessionRecapCard state={{ ...base, ...over }} onToggle={() => {}} onDismiss={() => {}} onGenerate={() => {}} />,
);

describe("SessionRecapCard", () => {
  it("expanded card shows summary and next steps", () => {
    const html = render();
    expect(html).toContain('data-testid="session-recap-card"');
    expect(html).toContain("修复登录重试竞态，准备合并。");
    expect(html).toContain("recap.nextSteps");
    expect(html).toContain("补测试");
    expect(html).toContain("合并 PR");
    expect(html).toContain('aria-expanded="true"');
  });

  it("entrance animates in (slide+fade) and the expanded body fades in; reduced-motion guarded", () => {
    const expanded = render();
    // 卡片根节点：共享入场动效类（淡入 + 上移 6px）
    expect(expanded).toMatch(/class="anim-slide-in[^"]*"/);
    // 展开正文：轻微淡入
    expect(expanded).toMatch(/class="animate-fade-in[^"]*border-t/);
    // 加载态也走同一入场（卡片从无到有时播放）
    expect(render({ recap: null, loading: true })).toContain("anim-slide-in");
    // 折叠态不渲染正文（无淡入节点）
    expect(render({ expanded: false })).not.toContain("animate-fade-in");
  });

  it("collapsed card keeps summary but hides next steps", () => {
    const html = render({ expanded: false });
    expect(html).toContain("修复登录重试竞态，准备合并。");
    expect(html).not.toContain("补测试");
    expect(html).toContain('aria-expanded="false"');
  });

  it("dismissed recap is hidden until a new one arrives", () => {
    expect(render({ dismissedAt: base.recap!.generated_at })).toBe("");
    expect(render({ dismissedAt: base.recap!.generated_at - 1 })).not.toBe("");
  });

  it("loading without a recap shows the progress state", () => {
    const html = render({ recap: null, loading: true });
    expect(html).toContain("recap.loading");
    expect(html).not.toContain("补测试");
  });

  it("manual failure shows an error with retry and no empty card when idle", () => {
    const html = render({ recap: null, error: "model_unavailable" });
    expect(html).toContain("recap.errorModel");
    expect(html).toContain("recap.retry");
    expect(render({ recap: null, loaded: true })).toBe("");
  });
});
