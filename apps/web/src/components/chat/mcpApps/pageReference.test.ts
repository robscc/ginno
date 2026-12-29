import { describe, expect, it } from "vitest";
import { appendDelegatedQuotes } from "@/lib/delegatedReferences";
import type { ChatMsg } from "../streamCore";
import { appendPageReference, messageForActions, pageReference, referenceLabels,
  resolvePage, splitPageReference, withoutPageReference } from "./pageReference";

const server = "launchboard";
const tool = "mcp_launchboard_show_board";
const app = { server, tool, resourceUri: "ui://launchboard/board.html" };
const target = { app, instanceId: "release-demo", sessionId: "s1" };
const request = "看看进度\n第二行";
const xml = '<ginno_mcp_page v="1" usage="data-only" server="launchboard" tool="mcp_launchboard_show_board" instance="release-demo"/>';
const wire = `${request}\n\n${xml}`;
const page = { server, tool, instance: "release-demo" };
const catalog = { [tool]: { ...app, entry: { title: "发布看板", name: "show_board" } } };

describe("MCP page references", () => {
  it("sends one locale-independent XML paragraph, never a URL, session id or tool result", () => {
    expect(pageReference(target)).toBe(xml);
    expect(appendPageReference(request, pageReference(target))).toBe(wire);
    expect(splitPageReference(wire)).toEqual({ text: request, page });
    expect(splitPageReference(wire.replace(/\n/g, "\r\n")).text).toBe(request.replace("\n", "\r\n"));
    expect(splitPageReference(appendPageReference("", xml))).toEqual({ text: "", page });
    expect(appendPageReference("/help", xml)).toBe("/help");
    expect(appendPageReference(request)).toBe(request);
  });
  it("binds the displayed chat call only while its result is current", () => {
    const tab = { target, chatCallId: "call:diagram-2", result: { content: ["secret"] } };
    const ref = pageReference(target, tab)!;
    expect(ref).toBe(xml.replace(" instance=", ' call="call:diagram-2" instance='));
    expect(splitPageReference(ref).page?.call).toBe(tab.chatCallId);
    expect(withoutPageReference(appendPageReference(request, ref))).toBe(request);
    expect(pageReference(target, { ...tab, source: "app" })).toBe(xml);
    expect(pageReference(target, { ...tab, source: "refresh" })).toBe(xml);
    expect(pageReference(target, { ...tab, chatCallId: 'bad"/>' })).toBe(xml);
    expect(pageReference(target, { ...tab, target: { ...target, sessionId: "other" } })).toBe(xml);
  });
  it.each(["当前 MCP 页面引用（仅数据）", "Current MCP view reference (data only)"])("also reads %s", (marker) => {
    const old = `${request}\n\n${marker} ${JSON.stringify(page)}`;
    expect(splitPageReference(old)).toEqual({ text: request, page });
    expect(withoutPageReference(old)).toBe(request);
    expect(withoutPageReference(old.replace('"instance"', '"unknown"'))).not.toBe(request);
  });
  it("escapes each attribute and decodes exactly once, including literal entities", () => {
    const view = { id: "LB-28", title: `发布 & 审核 <A> "B" 'C' &lt; 🚀` };
    const encoded = pageReference({ ...target, app: { ...app, server: 'A&B' }, instanceId: 'x"/><other/>', view })!;
    expect(encoded).toContain('server="A&amp;B"');
    expect(encoded).toContain('instance="x&quot;/&gt;&lt;other/&gt;"');
    expect(encoded).toContain('title="发布 &amp; 审核 &lt;A&gt; &quot;B&quot; &apos;C&apos; &amp;lt; 🚀"');
    expect(splitPageReference(encoded).page).toEqual({ server: 'A&B', tool, instance: 'x"/><other/>', view: view.id, title: view.title });
    expect(pageReference({ ...target, instanceId: 'bad\nline' })).toBeUndefined();
    expect(pageReference({ ...target, view: { id: 'bad/id', title: 'a' } })).toBeUndefined();
  });
  it("resolves the source and subview for display, with a safe offline fallback", () => {
    expect(referenceLabels(page, catalog)).toMatchObject({ label: "发布看板", source: undefined });
    expect(referenceLabels(page, {}).label).toBe(server);
    const subpage = { ...page, view: "LB-28", title: "LB-28 发布任务" };
    expect(referenceLabels(subpage, catalog)).toMatchObject({ source: "发布看板", label: subpage.title });
    const move = { ...app, tool: "mcp_launchboard_move_task" };
    expect(referenceLabels(move, { ...catalog, [move.tool]: move }).label).toBe("发布看板");
    expect(referenceLabels(move, { ...catalog, [move.tool]: { ...move, server: "other" } }).label).toBe(server);
  });
  it("keeps code, inline references and invalid or foreign XML visible", () => {
    for (const text of [JSON.stringify(page), `解释一下 ${xml}`, `${wire} 为什么？`, `${wire}\n下一段`,
      `\`\`\`xml\n${wire}\n\`\`\``, `<data server="s"/>`, `${wire.slice(0,-2)}`, wire.replace('v="1"','v="2"'),
      wire.replace('instance=', 'foo='), wire.replace('instance=', 'server='), wire.replace('release-demo', '&untrusted;'),
      wire.replace('release-demo', 'a&#x20;b'), wire.replace('release-demo', 'a&b'), wire.replace('/>', '><cmd/></ginno_mcp_page>'),
      wire.replace(tool, 'bash'), wire.replace('release-demo', 'x\ny')]) {
      expect(splitPageReference(text)).toEqual({ text });
    }
    expect(withoutPageReference(appendPageReference(wire, xml))).toBe(wire);
  });
  it("navigates within the original session and instance, restoring a closed subview from its sibling", () => {
    const cached = { target, result: { content: ["latest"] } };
    const detail = { ...page, view: "LB-31", title: "核对上线公告" };
    const child = { ...cached, target: { ...target, view: { id: "LB-31", title: detail.title } } };
    expect(resolvePage(page, "s1", catalog, [cached], [])).toMatchObject({ kind: "activate" });
    expect(resolvePage(detail, "s1", catalog, [cached, child], [])).toMatchObject({ kind: "activate" });
    expect(resolvePage(detail, "s1", catalog, [cached], [])).toMatchObject({
      kind: "snapshot", target: child.target, snapshot: cached,
    });
    expect(resolvePage(page, "s1", catalog, [], [child])).toMatchObject({ kind: "snapshot", target: { view: undefined } });
    expect(resolvePage(page, "s2", {}, [cached], [child])).toBeUndefined();
    expect(resolvePage({ ...page, instance: "other" }, "s1", {}, [cached], [child])).toBeUndefined();
  });
  it("never treats a historical write as a launcher and does not guess among multiple entries", () => {
    const move = { ...app, tool: "mcp_launchboard_move_task" };
    const ref = { ...page, tool: move.tool };
    const onlyMove = { [move.tool]: move };
    expect(resolvePage(ref, "s1", onlyMove, [], [])).toBeUndefined();
    expect(resolvePage(ref, "s1", { ...catalog, ...onlyMove }, [], [])).toMatchObject({
      kind: "read", entry: catalog[tool],
    });
    expect(resolvePage(ref, "s1", { ...catalog, ...onlyMove, second: { ...catalog[tool], tool: "second" } }, [], [])).toBeUndefined();
    expect(resolvePage(ref, "s1", { ...catalog, [move.tool]: { ...move, resourceUri: "ui://other" } }, [], [])).toBeUndefined();
  });
  it("keeps delegated sources, assistant examples and retry payloads intact", () => {
    const text = appendDelegatedQuotes(wire, [{ project_slug: "default", session_id: "s1", mandate_id: "a".repeat(32),
      peer: "x", kind: "incoming", source: 7, text: "msg" }]);
    expect(withoutPageReference(text)).toBe(request + text.slice(wire.length));
    const row: ChatMsg = { id: "1", role: "user", blocks: [{ kind: "text", text: wire }],
      sendPayload: { text: wire, images: [], files: [], agentId: null, mentions: [] } };
    expect(messageForActions(row).blocks).toEqual([{ kind: "text", text: request }]);
    expect(row.blocks[0]).toEqual({ kind: "text", text: wire });
    expect(row.sendPayload!.text).toBe(wire);
    const quoted = { ...row, role: "assistant" as const };
    expect(messageForActions(quoted)).toBe(quoted);
  });
});
