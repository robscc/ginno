/**
 * ProcessFold 直播态契约（2026-12-26 用户反馈：实时渲染时气泡多次上下晃动）。
 *
 * 直播组使用单行头，预览最多 3 行，明细
 * 不内联展开，点击后走弹窗（role=dialog + 可滚动容器）。已结束的组保持原样。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { Block } from "./types";
import { PREVIEW_ROWS } from "./processGroups";
import { ProcessFold } from "./ProcessFold";
import { ToolRowStatus } from "./ToolRow";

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

const render = (streaming: boolean, list: Block[] = blocks, tail = true) => renderToStaticMarkup(
  <ProcessFold blocks={list} indexes={list.map((_, i) => i)} streaming={streaming} tail={tail}
    offline={false} parked={false}>{children}</ProcessFold>,
);

describe("ProcessFold 直播态：紧凑预览 + 弹窗明细", () => {
  it("直播组总是折叠卡（不再内联展开），头部是弹窗触发器", () => {
    const html = render(true);
    expect(html).toContain('data-process-fold=""');
    expect(html).toContain('data-process-live=""');
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("data-inline-child");
    expect(html).not.toContain('data-process-dialog=""');
  });

  it("预览最多 3 行高度（4.5rem），只渲染最后 3 条记录", () => {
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

  it("单个工具只占一行预览", () => {
    const single = [tool("only", "bash", { argsPreview: "ls" })];
    const html = render(true, single);
    expect(html).toContain('data-process-fold=""');
    expect(html).toContain('data-process-preview=""');
    expect(html.match(/data-process-preview-row=""/g)).toHaveLength(1);
    expect(html).toContain('style="height:1.5rem"');
  });

  it.each([true, false])("单条思考摘要保留标题和一行预览（接收中 %s）", (receiving) => {
    const html = render(true, [{ kind: "reasoning_summary", requestId: "r1", parts: [], receiving }]);
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html.match(/data-process-preview-row=""/g)).toHaveLength(1);
    expect(html).toContain('style="height:1.5rem"');
  });

  it("两条记录只占两行预览", () => {
    expect(render(true, blocks.slice(0, 2))).toContain('style="height:3rem"');
  });

  it("思考行在正文已开始输出后不再转圈（tail=false）", () => {
    const thinking: Block[] = [{ kind: "thinking", text: "done thinking" }];
    expect(render(true, thinking, true)).toContain("animate-spin");
    expect(render(true, thinking, false)).not.toContain("animate-spin");
  });

  it("只有工具行带「工具 ·」前缀，思考摘要/回报/清单行不带", () => {
    const toolOnly = render(true, [tool("only", "bash", { argsPreview: "ls" })]);
    expect(toolOnly).toContain("tools.prefix");
    const summary = render(true, [{ kind: "reasoning_summary", requestId: "r1", parts: [], receiving: false }]);
    expect(summary).not.toContain("tools.prefix");
    expect(summary).toContain("process.reviewed");
    const report = render(true, [{ kind: "subagent_result", sessionId: "c1", summary: "ok" }]);
    expect(report).not.toContain("tools.prefix");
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

describe("ToolRowStatus 状态图标槽位", () => {
  it("running 与其它状态占同一 16px 槽位（不再因 12px 图标导致后续文字错位）", () => {
    for (const state of ["success", "failed", "interrupted", "waiting", "running"] as const) {
      const html = renderToStaticMarkup(<ToolRowStatus state={state} decorative />);
      expect(html).toContain("h-4 w-4");
    }
    expect(renderToStaticMarkup(<ToolRowStatus state="running" decorative />)).toContain("animate-spin");
  });
});
