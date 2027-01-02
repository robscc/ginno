import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { SessionRecapState } from "./useSessionRecap";
import { recapVersion } from "@/lib/recapDismissal";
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
  dismissedVersion: null,
};

const render = (
  over: Partial<SessionRecapState> = {},
  opts: { stepDisabled?: boolean; hasDraft?: boolean } = {},
) => renderToStaticMarkup(
  <SessionRecapCard
    state={{ ...base, ...over }}
    onToggle={() => {}}
    onDismiss={() => {}}
    onGenerate={() => {}}
    onRunStep={() => {}}
    onEditStep={() => {}}
    hasDraft={opts.hasDraft}
    stepDisabled={opts.stepDisabled}
  />,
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

  it("next-step rows reveal a Run button on hover/focus (hidden by default)", () => {
    const html = render();
    // 两条建议各有执行和编辑操作。
    expect(html.match(/data-testid="recap-step-run"/g)?.length).toBe(2);
    expect(html.match(/data-testid="recap-step"/g)?.length).toBe(2);
    expect(html).toContain("group/step");
    // 默认不可见不可点（只在 hover / focus-within / focus-visible 时显形）
    expect(html).toContain("opacity-0");
    expect(html).toContain("pointer-events-none");
    expect(html).toContain("group-hover/step:opacity-100");
    expect(html).toContain("group-hover/step:pointer-events-auto");
    expect(html).toContain("group-focus-within/step:opacity-100");
    expect(html).toContain("focus-visible:opacity-100");
    // 按钮文案与无障碍标签（含步骤文本）
    expect(html).toContain("recap.runStep");
    expect(html).toContain("recap.runStepAria:补测试");
    expect(html).toContain("recap.runStepHint");
  });

  it("step buttons are disabled when the session cannot send right now", () => {
    const html = render({}, { stepDisabled: true });
    expect(html.match(/disabled=""/g)?.length).toBe(4);
    expect(html.match(/data-testid="recap-step-run"/g)?.length).toBe(2);
    expect(html).toContain("recap.runStepDisabled");
  });

  it("Run button wiring: click calls onRunStep(step) with the step text", () => {
    const src = readFileSync(fileURLToPath(new URL("./SessionRecapCard.tsx", import.meta.url)), "utf8");
    expect(src).toContain("onClick={() => onRunStep(step)}");
    expect(src).toContain("onRunStep: (step: string) => void;");
  });

  it("collapsed card keeps summary but hides next steps", () => {
    const html = render({ expanded: false });
    expect(html).toContain("修复登录重试竞态，准备合并。");
    expect(html).not.toContain("补测试");
    expect(html).toContain('aria-expanded="false"');
  });

  it("dismissed recap is hidden until a new one arrives", () => {
    const dismissedVersion = recapVersion(base.recap!);
    expect(render({ dismissedVersion })).toBe("");
    expect(render({ dismissedVersion, loading: true })).toBe("");
    expect(render({ dismissedVersion, error: "network" })).toBe("");
    expect(render({ dismissedVersion, recap: { ...base.recap!, content_hash: "new" } })).not.toBe("");
  });

  it("protects drafts and offers useful exports only for the available content", () => {
    const draft = render({}, { hasDraft: true });
    expect(draft).not.toContain("recap-step-run");
    expect(draft).toContain("recap.append");
    expect(draft).toContain("recap.copyHandoff");
    expect(draft).toContain("recap.copyChecklist");
    const summary = render({ recap: { ...base.recap!, next_steps: [] } });
    expect(summary).toContain("recap.copySummary");
    expect(summary).not.toContain("recap.copyChecklist");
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
