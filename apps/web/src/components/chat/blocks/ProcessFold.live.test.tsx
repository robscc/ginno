/**
 * ProcessFold 直播态契约（2026-12-26 用户反馈：实时渲染时气泡多次上下晃动）。
 *
 * 直播组固定高度：单行 32px 头 + 固定 3 行预览（4.5rem = 3×1.5rem），明细
 * 不内联展开，点击后走弹窗（role=dialog + 可滚动容器）。已结束的组保持原样。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Block } from "./types";
import { PREVIEW_ROWS } from "./processGroups";
import { ProcessFold } from "./ProcessFold";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

const tool = (id: string, name: string, extra: Partial<Extract<Block, { kind: "tool" }>> = {}): Block =>
  ({ kind: "tool", id, name, pending: false, content: "OK", ...extra });

const blocks: Block[] = [
  tool("t1", "read_file", { argsPreview: "/repo/src/old.ts" }),
  tool("t2", "bash", { argsPreview: "npm test" }),
  tool("t3", "edit_file", { argsPreview: "/repo/src/new.ts" }),
  tool("t4", "bash", { pending: true, argsStream: "pytest -q" }),
];
const children = <div data-inline-child="">INLINE</div>;

const render = (streaming: boolean, list: Block[] = blocks) => renderToStaticMarkup(
  <ProcessFold blocks={list} indexes={list.map((_, i) => i)} streaming={streaming} tail
    offline={false} parked={false}>{children}</ProcessFold>,
);

describe("ProcessFold 直播态：固定高度卡 + 弹窗明细", () => {
  it("直播组总是折叠卡（不再内联展开），头部是弹窗触发器", () => {
    const html = render(true);
    expect(html).toContain('data-process-fold=""');
    expect(html).toContain('data-process-live=""');
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("data-inline-child");
    expect(html).not.toContain('data-process-dialog=""');
  });

  it("预览固定 3 行高度（4.5rem），只渲染最后 3 条记录", () => {
    const html = render(true);
    expect(html).toContain('data-process-preview=""');
    expect(html).toContain('style="height:4.5rem"');
    expect(html.match(/data-process-preview-row=""/g)).toHaveLength(PREVIEW_ROWS);
    // t1（old.ts）被挤出最后 3 条；t4 pending 行带省略号 + 参数尾部
    expect(html).not.toContain("old.ts");
    expect(html).toContain("new.ts");
    expect(html).toContain("pytest -q");
    expect(html).toContain("…");
  });

  it("单块短组在直播期也走固定卡（避免 内联↔折叠 来回切换）", () => {
    const single = [tool("only", "bash", { argsPreview: "ls" })];
    const html = render(true, single);
    expect(html).toContain('data-process-fold=""');
    expect(html).toContain('data-process-preview=""');
    expect(html.match(/data-process-preview-row=""/g)).toHaveLength(1);
  });

  it("已结束的短组仍内联渲染明细，不出现直播预览", () => {
    const single = [tool("only", "bash", { argsPreview: "ls" })];
    const html = render(false, single);
    expect(html).not.toContain('data-process-live=""');
    expect(html).not.toContain('data-process-preview=""');
    expect(html).toContain("data-inline-child");
  });

  it("已结束的折叠组保持内联展开路径（无直播预览、无弹窗）", () => {
    const html = render(false, blocks.slice(0, 3));
    expect(html).toContain('data-process-fold=""');
    expect(html).not.toContain('data-process-preview=""');
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("data-inline-child");
    expect(html).not.toContain("data-process-dialog");
  });
});
