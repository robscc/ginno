/**
 * AgentMemoryPanel 渲染冒烟（node 环境，无 DOM）：react-dom/server 渲染初始
 * 「加载中」态——验收选择器与 a11y 容器齐全。交互态（ready/409 冲突/分享确认/
 * 草稿接受）依赖 useEffect + DOM 事件，留给打包 UI e2e（test_packaged_ui_agent_memory.py）。
 * 默认导出 + props { agentId } 的契约在这里钉住。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({ useLocale: () => "zh-CN" }));
vi.mock("@/lib/api/agentMemory", () => ({
  allAgentMemories: () => new Promise(() => {}),
  listAgentDrafts: () => new Promise(() => {}),
  getAgentWithPolicy: () => new Promise(() => {}),
  normalizePolicy: (p: unknown) => p,
  policyWarnings: () => [],
}));

import AgentMemoryPanel, { type AgentMemoryPanelProps } from "./AgentMemoryPanel";

describe("AgentMemoryPanel 初始渲染（loading 态）", () => {
  const html = renderToStaticMarkup(<AgentMemoryPanel agentId="dev" />);

  it("容器带 agentId 标识与 aria-label；加载中用 role=status", () => {
    expect(html).toContain('data-testid="agent-memory-panel"');
    expect(html).toContain('data-agent-id="dev"');
    expect(html).toMatch(/<section[^>]*aria-label="记忆边界"/);
    expect(html).toMatch(/role="status"/);
  });
  it("加载未完成：不渲染策略/条目/待审区块（不可写）", () => {
    expect(html).not.toContain('data-testid="agent-memory-policy"');
    expect(html).not.toContain('data-testid="agent-memory-entries"');
    expect(html).not.toContain('data-testid="agent-memory-review"');
  });
  it("props 契约：仅 agentId", () => {
    const props: AgentMemoryPanelProps = { agentId: "x" };
    expect(Object.keys(props)).toEqual(["agentId"]);
  });
});

import { sharedMarkers } from "./memoryP1/MemoryDocuments";
import { changedParts, Editor, MemoryReader } from "./memoryP1/MemoryReader";

describe("V6 scope isolation", () => {
  it("never assigns handwritten text to shared entries and keeps separate revisions", () => {
    const md = ["handwritten", "<!-- shared from agent:dev entry:e1 rev:1 -->", "first", "more handwritten",
      "<!-- shared from agent:other entry:e1 rev:2 -->", "other", "<!-- shared from agent:dev entry:e1 rev:3 -->",
      "inline <!-- shared from agent:dev entry:e2 rev:2 -->"].join("\r\n");
    expect(sharedMarkers(md,"dev")).toEqual([{entryId:"e1",revision:1},{entryId:"e1",revision:3}]);
    expect(sharedMarkers(md,"absent")).toEqual([]);
  });
  const parts = [
    {id:"a",title:"A",text:"# one\n\n# two",editable:true},
    {id:"b",title:"B",text:"readonly",editable:false},
    {id:"c",title:"C",text:"three",editable:true},
  ];
  it("diffs by id, excludes unchanged and read-only parts and preserves document whitespace", () => {
    const drafts = new Map([["a",parts[0].text],["b","wrong"],["c","  next\n"]]);
    expect(changedParts(parts,drafts,true)).toEqual([{...parts[2],text:"next"}]);
    expect(changedParts(parts,drafts,false)).toEqual([{...parts[2],text:"  next\n"}]);
    expect(changedParts(parts,new Map([["a"," "]]),true)[0].text).toBe("");
  });
  it("renders keyboard-searchable escaped text and labels the read-only section", () => {
    const out = renderToStaticMarkup(<MemoryReader zh={false} scope="index" title="Index" hint="Scope" parts={[{...parts[1],text:"<em>raw</em>"}]} reload={vi.fn()} onDirty={vi.fn()} onSave={vi.fn()}/>);
    expect(out).toContain('aria-label="Search text"');
    expect(out).toContain("&lt;em&gt;raw&lt;/em&gt;");
    expect(out).toContain("Read only");
    expect(out).toMatch(/<button[^>]*disabled=""[^>]*><svg[^>]*lucide-pencil/);
  });
});

it("全局正文空白禁止对比和保存，手写索引允许清空", () => {
  const snapshot = {zh:true, title:"doc", hint:"", initial:" \n\t", parts:[{id:"a", title:"A", text:"before", editable:true}], onSave:vi.fn(), onDirty:vi.fn(), reload:vi.fn()};
  const html = (scope:"global"|"index") => renderToStaticMarkup(<Editor snapshot={{...snapshot, scope}} done={vi.fn()}/>);
  expect(html("global")).toContain("全局正文不能为空");
  expect(html("global")).toMatch(/<button[^>]*disabled=""[^>]*>对比修改/);
  expect(html("index")).not.toMatch(/<button[^>]*disabled=""[^>]*>对比修改/);
});

it("归档全文允许搜索及全屏，禁用编辑", () => {
  const html = renderToStaticMarkup(<MemoryReader disabled zh scope="entries" title="A" hint="" parts={[{id:"a",title:"A",text:"doc",editable:true}]} reload={vi.fn()} onDirty={vi.fn()} onSave={vi.fn()}/>);
  expect(html).toContain("全屏");
  expect(html).not.toMatch(/<input[^>]*disabled=""/);
  expect(html).toMatch(/<button[^>]*disabled=""[^>]*>编辑此条/);
  expect(html).not.toMatch(/<button[^>]*disabled=""[^>]*><svg[^>]*lucide-maximize/);
});
