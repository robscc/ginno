/**
 * ModelConfigCard 键盘编辑入口（静态渲染契约）。
 *
 * ui-style：「模型名用独立按钮打开编辑，旁边的开关不触发展开」。钉住：
 *  1. 模型名是 <button data-model-edit>（可 Tab/Enter 到达），带 aria-expanded；
 *  2. 收起按钮带可读名称（不再是只有图标的裸按钮）。
 * Esc 收起 / 焦点归还由 e2e 实测。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { ModelConfig } from "@/lib/types";

vi.mock("next-intl", () => ({ useTranslations: () => (k: string) => k }));
import { deletionDefault } from "./modelConfigShared";
import { ModelConfigCard } from "./ModelConfigCard";

const cfg = { id: "c1", name: "Custom", protocol: "openai-compatible", base_url: "http://x", api_key: "k", enabled: true, models: ["m"], default_model: "m" } as unknown as ModelConfig;
const props = { cfg, isDefault: true, busy: false, onOpen: () => {}, onClose: () => {}, onToggle: () => {}, onSetDefault: () => {}, onAsk: () => {}, onDelete: () => {}, children: null };

describe("ModelConfigCard 键盘编辑入口", () => {
  it("收起态：模型名是带 aria-expanded=false 的按钮，aria-label 为展开", () => {
    const html = renderToStaticMarkup(<ModelConfigCard {...props} open={false} />);
    const btn = html.match(/<button[^>]*data-model-edit="c1"[^>]*>/)?.[0] ?? "";
    expect(btn).toContain('type="button"');
    expect(btn).toContain('aria-expanded="false"');
    expect(btn).toContain("expandAria");
    expect(html).not.toContain('role="switch"[^>]*aria-expanded');
  });

  it("展开态：模型名按钮 aria-expanded=true，收起钮有可读名称", () => {
    const html = renderToStaticMarkup(<ModelConfigCard {...props} open={true} />);
    expect(html.match(/data-model-edit="c1"[^>]*aria-expanded="true"|aria-expanded="true"[^>]*data-model-edit="c1"/)).not.toBeNull();
    expect(html).toContain('aria-label="collapseCard"');
  });
});


describe("model configuration deletion", () => {
  const backup = { ...cfg, id: "backup", name: "Z" };
  const voice = { ...cfg, id: "voice", kind: "asr" as const };
  const disabled = { ...cfg, id: "disabled", enabled: false };

  it.each([false, true])("unmounts both actions when closed, editing=%s", open => {
    const html = renderToStaticMarkup(<ModelConfigCard {...props} open={open} />);
    expect(html).toMatch(/data-model-trash="c1"[^>]+aria-expanded="false"/);
    expect(html).not.toContain("data-model-confirm");
    expect(html).not.toContain(">cancel<");
  });

  it("uses server order and skips ASR and inactive configs", () => {
    const configs = [cfg, voice, disabled, backup, { ...cfg, id: "a", name: "A" }];
    expect(deletionDefault(configs, cfg.id, cfg.id)).toBe(backup);
    expect(deletionDefault(configs, cfg.id, voice.id)).toBe(cfg);
    expect(deletionDefault([cfg, voice, disabled], cfg.id, cfg.id)).toBeUndefined();
  });

  it("disables deletion without a chat fallback and warns about the draft", () => {
    const html = renderToStaticMarkup(<ModelConfigCard {...props} open confirmation={{}} />);
    expect(html).toContain("deleteNoDefault");
    expect(html).toContain("deleteDraft");
    expect(html).toMatch(/data-model-confirm="c1"[^>]*disabled/);
    expect(html.indexOf(">cancel<")).toBeLessThan(html.indexOf("data-model-confirm"));
  });

  it("hides retry for a protected reference", () => {
    const html = renderToStaticMarkup(<ModelConfigCard {...props} open={false}
      confirmation={{ next: backup, error: "Writer", blocked: true }} />);
    expect(html).toContain('role="alert"');
    expect(html).toContain("Writer");
    expect(html).not.toContain("data-model-confirm");
  });
});
