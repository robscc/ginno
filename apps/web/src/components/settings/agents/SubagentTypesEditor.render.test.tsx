/**
 * SubagentTypesEditor 全局类型卡的紧凑尺寸契约（node 环境，静态渲染）。
 *
 * 2026-12-26 反馈「按钮跟框都太大」：类型卡是 40px 一行的紧凑列表行，不再是
 * 44px 实心紫大按钮 + p-3 大卡片；e2e（test_packaged_ui_a13_config_subagents.py）
 * 仍依赖 `div.cursor-pointer span.font-mono` 与 `button[aria-label*=globalEdit]`。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { SubagentTypeInfo } from "@/lib/runtime";
import { SubagentTypesEditor } from "./SubagentTypesEditor";

vi.mock("next-intl", () => ({
  useLocale: () => "zh-CN",
  useTranslations: () => (k: string) => k,
}));

const types: SubagentTypeInfo[] = [
  {
    revision: "r1",
    name: "explore",
    description: "只读调研。代码库探查、资料搜集、定位实现与依赖关系。",
    model: "deepseek/deepseek-flash",
    tools_allow: ["read_file", "glob_files", "grep_files", "web_search", "web_fetch"],
    body: "you are explore",
  },
  {
    revision: "r2",
    name: "implementer",
    description: "并行实现。在明确的文件范围内独立完成一块编码任务。",
    model: "",
    tools_allow: [],
    body: "you are implementer",
  },
];

const html = () => renderToStaticMarkup(<SubagentTypesEditor subTypes={types} onUpdated={() => {}} />);

describe("SubagentTypesEditor 全局类型卡", () => {
  it("按钮走 ui-action 小尺寸、不换行、不再是 44px 实心紫块", () => {
    const out = html();
    expect(out).toContain('aria-label="globalEdit explore"');
    expect(out).not.toMatch(/\bmin-h-11\b/);
    expect(out).not.toMatch(/bg-violet\s[^"]*text-white|text-white[^"]*bg-violet/);
    const button = out.match(/<button[^>]*aria-label="globalEdit explore"[^>]*>/)?.[0] ?? "";
    expect(button).toContain("ui-action");
    expect(button).toContain("whitespace-nowrap");
    expect(button).toContain("text-violet");
    expect(button).toContain("shrink-0");
  });

  it("卡片收紧：px-2.5 py-1.5、gap-2 网格、列宽下限 340px（窄容器不挤成三列）", () => {
    const out = html();
    expect(out).toContain("px-2.5 py-1.5");
    expect(out).toContain("minmax(min(100%, 340px), 1fr)");
    expect(out).toContain("grid gap-2");
    expect(out).not.toContain("p-3");
    expect(out).not.toContain("minmax(280px");
  });

  it("行内元素按五档字号并保住 e2e 选择器：类型名 font-mono、说明单行截断", () => {
    const out = html();
    expect(out).toContain('span class="shrink-0 font-mono text-body text-txt">explore</span>');
    expect(out).toContain("truncate text-meta text-faint");
    // 空 tools_allow = 不收紧的徽标仍在
    expect(out).toContain("emptyAllowsAll");
    expect(out).toContain("cursor-pointer");
  });
});
