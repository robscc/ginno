import { describe, expect, it } from "vitest";
import { maskPartialSources, parseSources, stripSources } from "./sources";

describe("侧问和主对话的来源解析", () => {
  it("标签逐字到达时不泄露机器文本，保留正文中的比较符号", () => {
    const text = "a < b";
    const tail = "<ginno_citations>web|https://example.org/doc|note=[依据]</ginno_citations>";
    for (let i = 1; i <= tail.length; i++) {
      expect(maskPartialSources(stripSources(text + tail.slice(0, i)))).toBe(text);
    }
    expect(stripSources("说明<ginno_citations></ginno_citations>")).toBe("说明");
  });

  it("多段引用按出现顺序汇总、去重，排除未完成的引用", () => {
    const wiki = "<ginno_wiki_citations>wiki|Notes/a.md|note=[背景]</ginno_wiki_citations>";
    const web = "<ginno_citations>web|https://example.org/doc|note=[依据]</ginno_citations>";
    const answer = `一${wiki}二${web}${wiki}<ginno_citations>web|unfinished`;
    expect(stripSources(answer)).toBe("一二");
    expect(parseSources(answer)).toEqual([
      { kind: "wiki", ref: "Notes/a.md", note: "背景" },
      { kind: "web", ref: "https://example.org/doc", note: "依据" },
    ]);
  });
});
