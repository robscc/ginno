import { describe, expect, it } from "vitest";
import { PANEL_WIDTH_MAX, PANEL_WIDTH_MAX_BROWSER, panelOpenForContent, panelWidthMax } from "@/lib/store/useRightPanel";
import { workspaceWidths } from "./useWorkspaceLayout";

describe("chat reading space", () => {
  it("keeps the drawer across the old threshold and reserves space before going inline", () => {
    for (const n of [900, 1031, 1032, 1179]) expect(workspaceWidths(n, 288, true).mode).toBe("drawer");
    expect(workspaceWidths(390, 288, true).mode).toBe("single");
    expect(workspaceWidths(1180, 288, true)).toMatchObject({ mode: "inline", rightMax: 280 });
    expect(workspaceWidths(1280, 288, true)).toMatchObject({ left: 288, mode: "inline", rightMax: 380 });
  });

  it("uses actual available width and keeps the code editor budget", () => {
    expect(workspaceWidths(1032, 288, false).mode).toBe("inline");
    expect(workspaceWidths(1280, 400, true).mode).toBe("drawer");
    expect(workspaceWidths(1120, 288, true, true)).toMatchObject({ mode: "inline", rightMax: 368 });
    expect(workspaceWidths(1600, 288, true, true).rightMax).toBeGreaterThanOrEqual(720);
  });

  it("lets the browser tab grow as wide as the code editor", () => {
    expect(panelWidthMax("browser")).toBe(PANEL_WIDTH_MAX_BROWSER);
    expect(panelWidthMax("browser")).toBeGreaterThan(PANEL_WIDTH_MAX);
    expect(panelWidthMax("artifacts")).toBe(PANEL_WIDTH_MAX);
    // wide=true (code/browser) keeps only the minimum chat width, so at 1600
    // the panel can reach >= 720 (was capped at 560 before).
    expect(workspaceWidths(1600, 288, true, true).rightMax).toBeGreaterThanOrEqual(720);
  });

  it("follows artifacts only until an explicit panel preference is set", () => {
    expect(panelOpenForContent(undefined, "artifacts", false)).toBe(false);
    expect(panelOpenForContent(undefined, "artifacts", true)).toBe(true);
    expect(panelOpenForContent(undefined, "running", false)).toBe(true);
    expect(panelOpenForContent(true, "artifacts", false)).toBe(true);
    expect(panelOpenForContent(false, "artifacts", true)).toBe(false);
  });
});
