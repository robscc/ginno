import { describe, expect, it } from "vitest";
import { unified } from "unified";
import parse from "remark-parse";
import gfm from "remark-gfm";
import { literalParagraph, literalTable, fenceInfo, planMarkdown, type MarkdownPlan } from "./markdownPlan";

const parser = unified().use(parse).use(gfm);
const tree = (pieces: string[]) => JSON.stringify(pieces.flatMap(s => parser.parse(s).children),
  (key, value) => key === "position" ? undefined : value);

describe("streaming GFM", () => {
  it.each([
    "intro\n```js\nlet x = 1;\n```\nnext\n\nlast",
    "intro\n\n1. first\n\n   - nested\n\n     text\n\n2. second\n\nend",
    "A\n===\n\n> quote\ncontinued\n>\n> next\n\n~~~js\n\n**literal**\n~~~\n\nend",
    "A\n\n|a|b|\n|:-|--:|\n|x\\|y|`z`|\n\nend",
    "[first][x]\n\nsecond[^1]\n\n[x]: https://example.org\n\n[^1]: note",
    "A\n\n<script>\n\nx\n\n</script>\n\nB\n---\n\n    indented\n\n    more",
    "A\n\n- b\n\n- c\n\n  ```\n\n  code\n  ```\n\nend",
  ])("matches full parse at every character of %s", source => {
    let plan: MarkdownPlan | undefined;
    for (let i = 1; i <= source.length; i++) {
      const text = source.slice(0, i);
      plan = planMarkdown(text, plan);
      const parts = [...plan.stable, plan.tail].map(p => p.source);
      expect(parts.join("")).toBe(text);
      expect(tree(parts)).toEqual(tree([text]));
    }
  });
  it("retains prefix identity and invalidates on rewrite or later definitions", () => {
    const p = planMarkdown("one [x]\n\ntwo");
    expect(p.stable).toHaveLength(1);
    expect(planMarkdown(p.source + "!", p).stable).toBe(p.stable);
    expect(planMarkdown("new", p).stable).toEqual([]);
    expect(planMarkdown(p.source + "\n\n[x]: /a", p).stable).toEqual([]);
  });
  it("batches only proven prose and keeps the last Setext candidate live", () => {
    const prefix = "章节 **bold** and `inline` text\ncontinued\n\n".repeat(300);
    const p = planMarkdown(prefix + "Heading");
    expect(p.stable.length).toBeLessThan(5);
    expect(p.tail.source).toBe("Heading");
    const next = planMarkdown(p.source + "\n---", p);
    expect(tree([...next.stable, next.tail].map(piece => piece.source))).toBe(tree([next.source]));
    expect(planMarkdown("\n\n" + "A".repeat(5000)).stable).toEqual([]);
    const nested = planMarkdown("~~~\n" + prefix + "Heading");
    expect(nested.stable).toEqual([]);
  });
  it("restricts literal shortcuts", () => {
    const text = "字".repeat(2100);
    expect(literalParagraph(text)).toBe(true);
    expect(literalParagraph(text + "*b*")).toBe(false);
    const table = `|a|b|\n|--|--|\n|${text}|b|`;
    expect(literalTable(table)?.cols).toBe(2);
    for (const extra of ["\n|a\\|b|c|", "\n|**b**|c|", "\n\n|a|b|", "\n|x|y|z|"]) expect(literalTable(table + extra)).toBeUndefined();
    expect(fenceInfo("````ts\n```\n")?.open).toBe(true);
    expect(fenceInfo("~~~ts\n  ~~~~\n")?.open).toBe(false);
    expect(fenceInfo("```mermaid\nflowchart")).toBeUndefined();
  });
});
