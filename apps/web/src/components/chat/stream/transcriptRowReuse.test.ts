// PERF-10D 结构契约（Node 无 DOM，真实组件渲染计数见 tests/transcript-reuse.mjs）。
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (name: string) => readFileSync(fileURLToPath(new URL(name, import.meta.url)), "utf8");
const list = read("./TranscriptList.tsx");
const blocks = read("../blocks.tsx");
const fold = read("../blocks/ProcessFold.tsx");

describe("transcript 行与工具卡复用", () => {
  it("静态行与工具卡通过 memo 边界隔离，回调按会话稳定", () => {
    expect(list).toMatch(/const TranscriptRow = memo\(function TranscriptRow/);
    expect(list).toMatch(/function useSessionEvent</);
    expect(list).toContain("useSessionEvent(sid, answerQuestion)");
    expect(list).toContain("useSessionEvent(session?.id, openFile)");
    expect(blocks).toMatch(/const BlockContent = React\.memo\(function BlockContent/);
    expect(blocks).toMatch(/React\.memo\(function UserBlocks/);
    expect(read("../streamCards.tsx")).toMatch(/export const AssistantBubble = memo\(/);
    expect(read("../blocks/toolBlocks.tsx")).toMatch(/export const ToolBlock = memo\(/);
  });

  it("折叠明细只在展开时构造，隐藏过程子块不预创建", () => {
    expect(fold).toContain("children: ReactNode | (() => ReactNode)");
    expect(fold).toContain('typeof children === "function" ? children() : children');
    expect(blocks).toContain("{() => indexes.map(index => renderStep(index, true))}");
    expect(blocks).not.toContain("const children: React.ReactNode[] = []");
    expect(blocks).not.toContain("grouped.set(index, children)");
  });

  it("保留 PERF-05 的 Markdown 会话键（同会话流式不重置、跨会话不串）", () => {
    expect(blocks).toContain('<Markdown key={`${imageSessionId ?? ""}:${index}`}');
  });
});
