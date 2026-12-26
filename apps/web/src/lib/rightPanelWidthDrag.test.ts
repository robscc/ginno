import { describe, expect, it } from "vitest";
import { clampRightPanelWidth, nextRightPanelWidth } from "./rightPanelWidthDrag";

describe("right-panel width drag math (PERF-10A)", () => {
  const MIN = 280;
  const MAX = 560;

  it("clamps into [min, max]", () => {
    expect(clampRightPanelWidth(400, MIN, MAX)).toBe(400);
    expect(clampRightPanelWidth(100, MIN, MAX)).toBe(MIN);
    expect(clampRightPanelWidth(900, MIN, MAX)).toBe(MAX);
  });

  it("the handle sits on the left edge: dragging right narrows the panel", () => {
    expect(nextRightPanelWidth(380, 20, MIN, MAX)).toBe(360);
    expect(nextRightPanelWidth(380, -20, MIN, MAX)).toBe(400);
  });

  it("respects both bounds regardless of how far the pointer travels", () => {
    expect(nextRightPanelWidth(300, 500, MIN, MAX)).toBe(MIN);
    expect(nextRightPanelWidth(500, -500, MIN, MAX)).toBe(MAX);
  });

  it("a workspace ceiling below the minimum wins (no impossible width)", () => {
    expect(nextRightPanelWidth(300, -20, MIN, 250)).toBe(250);
    expect(clampRightPanelWidth(380, MIN, 250)).toBe(250);
  });
});
