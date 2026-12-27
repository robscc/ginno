import { describe, expect, it } from "vitest";
import { appKey, applyResult, arrangeTab, closeTab, EMPTY, layoutJSON,
  restoreLayout, selectTab, validView, type Tab } from "./workspace";

const app = { server: "demo", tool: "mcp_demo_show", resourceUri: "ui://demo/main" };
const tab = (id: string, view?: string): Tab => ({
  target: { app, sessionId: "a", instanceId: id, view: view ? { id: view, title: "Task" } : undefined },
  result: { content: ["private-result"] }, chatCallId: "call1",
});
const open = (id: string) => selectTab(EMPTY, tab(id));

describe("session MCP app workspace", () => {
  it("deduplicates views without merging instances or sessions", () => {
    const a = tab("1", "item");
    const first = selectTab(open("1"), a);
    const next = selectTab(selectTab(first, a), tab("2"));
    expect(next.tabs).toHaveLength(3);
    expect(appKey(a.target)).not.toBe(appKey({ ...a.target, sessionId: "b" }));
    expect(next.selected).toBe(appKey(tab("2").target));
  });
  it("propagates to sibling views, preserving focus and ignoring replay", () => {
    const ws = selectTab(selectTab(open("1"), tab("1", "task")), tab("2"));
    const update = { ...app, instanceId: "1", result: { content: ["updated"] } };
    const latest = applyResult(ws, update);
    expect(latest.tabs.map(t => t.result?.content[0])).toEqual(["updated", "updated", "private-result"]);
    expect(latest.selected).toBe(ws.selected);
    expect(applyResult(latest, { ...update, result: { content: [] } }, "call1")).toBe(latest);
    expect(applyResult(latest, { ...update, server: "other" })).toBe(latest);
    expect(selectTab(latest, tab("1")).tabs[0].result).toBe(update.result);
  });
  it("pins, sorts, closes and chooses the adjacent tab", () => {
    const ws = selectTab(open("1"), tab("2"));
    const key = ws.selected!;
    const pinned = arrangeTab(ws, key);
    expect(pinned.tabs[0].pinned).toBe(true);
    expect(closeTab(pinned, key)).toBe(pinned);
    const sorted = arrangeTab(ws, key, appKey(ws.tabs[0].target));
    expect(appKey(sorted.tabs[0].target)).toBe(key);
    const closed = closeTab(sorted, key);
    expect(closed.selected).toBe(appKey(ws.tabs[0].target));
    expect(closeTab(closed, closed.selected!).selected).toBeNull();
  });
  it("restores layout without replaying or persisting payloads", () => {
    const ws = selectTab(open("main"), tab("main", "LB-28"));
    const raw = layoutJSON(ws);
    const legacy = JSON.stringify({ ...JSON.parse(raw), mode: "split" });
    expect(restoreLayout("a", legacy).selected).toBe(ws.selected);
    expect(layoutJSON(restoreLayout("a", legacy))).not.toContain('"mode"');
    expect(raw).not.toContain("private-result");
    expect(restoreLayout("a", raw).selected).toBe(ws.selected);
    expect(restoreLayout("a", raw).tabs[0].result).toBeUndefined();
    expect(restoreLayout("b", raw).selected).toBeNull();
    expect(restoreLayout("a", "oops")).toEqual(EMPTY);
    expect(restoreLayout("a", raw.replaceAll("ui://", "http://")).tabs).toHaveLength(0);
  });
  it("rejects invalid view metadata", () => {
    const t = tab("main", "LB-28");
    expect(validView({ id: "id", title: "bad\nlabel" })).toBe(false);
    expect(validView({ id: "http://bad", title: "url" })).toBe(false);
    expect(validView(t.target.view)).toBe(true);
  });
});
