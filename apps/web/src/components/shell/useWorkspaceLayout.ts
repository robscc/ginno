"use client";

import { useEffect, useState } from "react";
import { PANEL_WIDTH_MIN } from "@/lib/store/useRightPanel";
import { usePanelWidth } from "@/components/workflow/studio/PanelResizer";

export const SESSION_WIDTH_DEFAULT = 288;
const SESSION_WIDTH_MIN = 200;
const SESSION_WIDTH_MAX = 400;
const SINGLE_PANE_WIDTH = 640;
const CHAT_WIDTH_MIN = 400;
const READING_WIDTH = 560;
// The sidebar reserves room for the chat and a compact details panel before it grows.
const SESSION_WIDTH_RESERVE = CHAT_WIDTH_MIN + PANEL_WIDTH_MIN + 20;
// Room for the separators, borders and the skin's outer gutters.
// At 1280 keep both preferred widths (288 + 380) and a 560px reading area.
const WORKSPACE_CHROME = 52;
const CODE_CHROME = 64;

export function workspaceWidths(viewport: number, leftPreference: number, leftVisible: boolean, wide = false) {
  const leftMax = Math.max(SESSION_WIDTH_MIN, Math.min(SESSION_WIDTH_MAX, viewport - SESSION_WIDTH_RESERVE));
  const left = Math.min(leftPreference, leftMax);
  // wide: code editor / browser panel — chat keeps only CHAT_WIDTH_MIN so the
  // panel can grow past the reading-width reserve.
  const reserve = wide ? CHAT_WIDTH_MIN + CODE_CHROME : READING_WIDTH + WORKSPACE_CHROME;
  const rightMax = viewport - (leftVisible ? left : 0) - reserve;
  const mode = viewport < SINGLE_PANE_WIDTH ? "single" : rightMax < PANEL_WIDTH_MIN ? "drawer" : "inline";
  return { left, leftMax, rightMax, mode } as const;
}

export function useWorkspaceLayout(leftVisible: boolean, wide = false) {
  const [viewport, setViewport] = useState(1280);
  const [leftPreference, setLeftPreference] = usePanelWidth(
    "ginno-sidebar-width", SESSION_WIDTH_DEFAULT, SESSION_WIDTH_MIN, SESSION_WIDTH_MAX,
  );
  useEffect(() => {
    const measure = () => setViewport(window.innerWidth);
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, []);

  return { viewport, ...workspaceWidths(viewport, leftPreference, leftVisible, wide), setLeftPreference };
}
