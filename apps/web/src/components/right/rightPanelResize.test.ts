/* PERF-10A contract test: right-panel resizing stays local while dragging.
 * Node has no DOM here; the actual pointer/rAF behavior is exercised by the
 * headless-Chromium harness, and this file pins the wiring that makes it hold. */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const src = (url: string) => readFileSync(fileURLToPath(new URL(url, import.meta.url)), "utf8");
const RIGHT_PANEL = src("./RightPanel.tsx");
const HOOK = src("./useRightPanelDrag.ts");
const RESIZER = src("../workflow/studio/PanelResizer.tsx");

describe("RightPanel resize handle (PERF-10A)", () => {
  it("uses the local drag hook and never commits from the per-move onDrag path", () => {
    expect(RIGHT_PANEL).toContain("useRightPanelDrag({");
    expect(RIGHT_PANEL).toContain("onCommit: g.setRightPanelWidth");
    expect(RIGHT_PANEL).toContain("onDragStart={onDragStart}");
    expect(RIGHT_PANEL).toContain("onDrag={onDrag}");
    expect(RIGHT_PANEL).toContain("onDragEnd={onDragEnd}");
    expect(RIGHT_PANEL).toContain("onDragCancel={onDragCancel}");
    expect(RIGHT_PANEL).toContain("key={tab}");
    expect(RIGHT_PANEL).toContain("style={fullWidth ? undefined : { width: displayWidth }}");
    expect(RIGHT_PANEL).not.toContain("liveWidthRef");
    expect(RIGHT_PANEL).not.toContain("setRightPanelWidth(next)");
  });

  it("coalesces pointer moves into one local rAF update and commits once at drag end", () => {
    expect(HOOK).toContain("requestAnimationFrame(");
    expect(HOOK).toContain("onDragStart");
    expect(HOOK).toContain("onDragEnd");
    expect(HOOK).toContain("onDragCancel");
    // The commit lives in onDragEnd, after the drag transaction closes.
    const endDrag = HOOK.slice(HOOK.indexOf("const onDragEnd = useCallback"), HOOK.indexOf("const onDragCancel = useCallback"));
    expect(endDrag).toContain("onCommitRef.current(final)");
    const rafBody = HOOK.slice(HOOK.indexOf("requestAnimationFrame("), HOOK.indexOf("const onDragEnd"));
    expect(rafBody).not.toContain("onCommitRef.current");
  });

  it("PanelResizer exposes optional drag lifecycle callbacks without breaking onDrag-only callers", () => {
    expect(RESIZER).toContain("onDragStart?:");
    expect(RESIZER).toContain("onDragEnd?:");
    expect(RESIZER).toContain("onDragCancel?:");
    expect(RESIZER).toContain("onPointerCancel={cancelDrag}");
    expect(RESIZER).toContain("onLostPointerCapture={lostCapture}");
    expect(RESIZER).toContain("onDragStart?.()");
    expect(RESIZER).toContain("if (commit) onDragEnd?.();");
    expect(RESIZER).toContain("else onDragCancel?.();");
  });
});
