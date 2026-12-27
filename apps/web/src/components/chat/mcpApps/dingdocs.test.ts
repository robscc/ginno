import { afterEach, describe, expect, it, vi } from "vitest";
import { readMcpAppResult } from "@/lib/mcpApps";
import { changesDocument, documentTarget, lease, visibleRect, type ViewState } from "./dingdocs";

const app = { server: "dingdocs", tool: "mcp_dingdocs_open_document", resourceUri: "ui://dingdocs/app.html" };
const target = { nodeId: "ABcd1234".repeat(4), host: "sf-alidocs.dingtalk.com", title: "Example", documentRef: "ref" };
const payload = { ...target, kind: "adoc", view: "document" };
function result(fields = {}, source = {}) {
  return readMcpAppResult({ ...app, ...source, result: { content: [], structuredContent: { ...payload, ...fields } } })?.result;
}
const flush = () => new Promise(resolve => setTimeout(resolve, 0));
afterEach(() => vi.unstubAllGlobals());

describe("DingDocs host", () => {
  it("binds the actual result tool across workspace callbacks, never the tab name or a display copy", () => {
    const workspace = { ...app, tool: "mcp_dingdocs_show_workspace" };
    expect(documentTarget(workspace, result())).toEqual(target);
    expect(documentTarget(app, { ...result()! })).toBeUndefined();
    for (const source of [workspace, { server: "other" }, { resourceUri: "ui://other/app" }]) {
      expect(documentTarget(app, result({}, source))).toBeUndefined();
    }
  });
  it("only permits exact adoc targets", () => {
    expect(documentTarget(app, result({ host: "alidocs.dingtalk.com" }))?.host).toBe("alidocs.dingtalk.com");
    for (const invalid of [{ host: "sf-alidocs.dingtalk.com.evil" }, { host: "sf-login.dingtalk.com" },
      { nodeId: target.nodeId + "/" }, { nodeId: "123" }, { nodeId: "中".repeat(32) },
      { view: "workspace" }, { kind: "axls" }, { title: null }, { documentRef: "" }]) {
      expect(documentTarget(app, result(invalid))).toBeUndefined();
    }
  });
  it("retires a late open on session switch without displaying it", async () => {
    let resolve!: (state: ViewState) => void;
    const send = vi.fn().mockImplementationOnce(() => new Promise<ViewState>(done => { resolve = done; })).mockResolvedValue("hidden");
    const report = vi.fn();
    const view = lease(target, send, report);
    view.finish();
    view.finish();
    resolve("loading");
    await flush();
    expect(send.mock.calls).toEqual([[{ action: "open", host: target.host, node: target.nodeId }], [{ action: "close" }]]);
    expect(report).not.toHaveBeenCalled();
  });
  it("coalesces identical bounds, sends mode changes, hides, and closes", async () => {
    const send = vi.fn().mockResolvedValue("original");
    const view = lease(target, send, vi.fn());
    await flush();
    const rect = [1, 2, 300, 400, 900, 600];
    view.update(rect, true, 0);
    await flush();
    view.update(rect, true, 50);
    view.update(rect, false, 60);
    await flush();
    view.update(undefined, false, 70);
    await flush();
    view.finish();
    await flush();
    expect(send.mock.calls.map(([req]) => req.action)).toEqual(["open", "layout", "layout", "hide", "close"]);
  });
  it("withholds a clipped, covered or hidden surface", () => {
    vi.stubGlobal("innerWidth", 900);
    vi.stubGlobal("innerHeight", 600);
    const box = { left: 100, top: 100, right: 700, bottom: 500 };
    const surface = { isConnected: true, closest: () => null, getBoundingClientRect: () => box } as unknown as HTMLElement;
    const doc = { hidden: false, querySelectorAll: vi.fn().mockReturnValue([]), elementFromPoint: vi.fn().mockReturnValue(surface) };
    vi.stubGlobal("document", doc);
    expect(visibleRect(surface)).toEqual([100,100,600,400,900,600]);
    doc.elementFromPoint.mockReturnValueOnce({});
    expect(visibleRect(surface)).toBeUndefined();
    doc.querySelectorAll.mockReturnValueOnce([{ contains: () => false, getClientRects: () => [box] }]);
    expect(visibleRect(surface)).toBeUndefined();
    doc.hidden = true;
    expect(visibleRect(surface)).toBeUndefined();
    doc.hidden = false;
    box.bottom = 601;
    expect(visibleRect(surface)).toBeUndefined();
  });
});

it("preserves the document through auto-read and diff callbacks until a workspace reset", () => {
  const tools = ["open_document", "read_document", "list_watches", "get_document_changes", "show_workspace"];
  expect(tools.filter(t => changesDocument(`mcp_dingdocs_${t}`))).toEqual(["open_document", "show_workspace"]);
});
