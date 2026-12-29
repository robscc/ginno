"use client";

// useRightPanelControls — 右栏（详情面板）的打开/关闭/窄屏焦点归还与 ⌘\ / Esc
// 键盘接管（自 AppShell.tsx 机械拆出，行为逐字一致）。

import { useCallback, useEffect, useRef } from "react";
import type { useGinno } from "@/lib/store";
import type { SessionWorkTarget } from "@/components/chat/sessionWork";

export function useRightPanelControls({
  g,
  layoutMode,
  onWorkspace,
  single,
  drawer,
  expanded,
  focused,
  showRight,
  narrowPane,
  setNarrowPane,
  setFocusMode,
  setDrawerOpen,
  setDetailsExpanded,
  detailsToggleRef,
  narrowChatRef,
  sessionWorkTarget,
  setSessionWorkTarget,
  sessionWorkOrigin,
}: {
  g: ReturnType<typeof useGinno>;
  layoutMode: string;
  onWorkspace: boolean;
  single: boolean;
  drawer: boolean;
  expanded: boolean;
  focused: boolean;
  showRight: boolean;
  narrowPane: "sessions" | "chat" | "details";
  setNarrowPane: (pane: "sessions" | "chat" | "details") => void;
  setFocusMode: (v: boolean | ((p: boolean) => boolean)) => void;
  setDrawerOpen: (v: boolean | ((p: boolean) => boolean)) => void;
  setDetailsExpanded: (v: boolean | ((p: boolean) => boolean)) => void;
  detailsToggleRef: { current: HTMLButtonElement | null };
  narrowChatRef: { current: HTMLButtonElement | null };
  sessionWorkTarget: SessionWorkTarget | null;
  setSessionWorkTarget: (v: SessionWorkTarget | null | ((p: SessionWorkTarget | null) => SessionWorkTarget | null)) => void;
  sessionWorkOrigin: { current: { sessionId: string; trigger: HTMLButtonElement } | null };
}) {
  const { rightPanelOpen, rightPanelOpenRequest, setRightPanelOpen } = g;
  const lastRightRequest = useRef(rightPanelOpenRequest);
  // A drawer opens on an explicit action (including links to files and notices).
  // Resizing an inline panel into drawer mode leaves the composer accessible.
  // Switching away from a wide code editor may itself change the layout.
  // Keep an explicitly selected tab visible, while a resize still dismisses the drawer.
  const previous = useRef({ layoutMode, tab: g.rightTab, onWorkspace, showRight });
  useEffect(() => {
    const before = previous.current;
    previous.current = { layoutMode, tab: g.rightTab, onWorkspace, showRight };
    if (before.layoutMode === layoutMode && before.onWorkspace === onWorkspace) return;
    const switched = onWorkspace && before.onWorkspace && before.showRight && before.tab !== g.rightTab;
    setDrawerOpen(drawer && switched);
    if (switched && layoutMode === "inline" && !rightPanelOpen) setRightPanelOpen(true);
  }, [layoutMode, onWorkspace, showRight, g.rightTab, drawer, rightPanelOpen, setRightPanelOpen, setDrawerOpen]);
  // 窄屏（single）右栏是整屏「详情」面板：记下打开前的面板与焦点元素（通知铃等触发项），
  // 关闭时回到原面板并把焦点还给仍可见的触发项（P10-01；此前 Esc 后一律回「聊天」，
  // 铃铛随「会话」面板隐藏，焦点落到面板切换按钮——qa-shell D3）。
  const narrowRightOrigin = useRef<{ pane: "sessions" | "chat"; trigger: HTMLElement | null } | null>(null);
  useEffect(() => {
    if (!onWorkspace || lastRightRequest.current === rightPanelOpenRequest) return;
    lastRightRequest.current = rightPanelOpenRequest;
    setFocusMode(false);
    if (single) {
      narrowRightOrigin.current = {
        pane: narrowPane === "sessions" ? "sessions" : "chat",
        trigger: document.activeElement instanceof HTMLElement ? document.activeElement : null,
      };
      setNarrowPane("details");
    }
    if (drawer) setDrawerOpen(true);
  }, [drawer, narrowPane, onWorkspace, rightPanelOpenRequest, single]);

  const openSessionWork = (target: SessionWorkTarget, trigger: HTMLButtonElement) => {
    sessionWorkOrigin.current = { sessionId: target.sessionId, trigger };
    setSessionWorkTarget(target);
    g.setRightTab("running", { manual: true });
    setRightPanelOpen(true);
  };
  const completeSessionWorkReveal = useCallback((target: SessionWorkTarget) => {
    setSessionWorkTarget((current) => current === target ? null : current);
  }, []);
  useEffect(() => {
    setSessionWorkTarget((current) => current?.sessionId === g.activeSessionId ? current : null);
    if (sessionWorkOrigin.current?.sessionId !== g.activeSessionId) sessionWorkOrigin.current = null;
  }, [g.activeSessionId]);

  // toPane：用户显式点了某个面板按钮（如「聊天」）时回该面板，否则回打开前的面板。
  const closeRight = useCallback((toPane?: "sessions" | "chat") => {
    setDetailsExpanded(false);
    setSessionWorkTarget(null);
    const back = narrowRightOrigin.current;
    narrowRightOrigin.current = null;
    if (single) {
      setNarrowPane(toPane === "sessions" || toPane === "chat" ? toPane : (back?.pane ?? "chat"));
    } else if (drawer) setDrawerOpen(false);
    else setRightPanelOpen(false);
    const origin = sessionWorkOrigin.current;
    sessionWorkOrigin.current = null;
    const restoreFocus = () => {
      const trigger = origin?.sessionId === g.activeSessionId
        ? origin?.trigger
        : (single ? back?.trigger : null);
      const fallback = single ? narrowChatRef.current : detailsToggleRef.current;
      // 触发项已隐藏（面板收起）时不抢焦点，落到可见的兜底按钮。
      (trigger?.getClientRects().length ? trigger : fallback)?.focus({ preventScroll: true });
    };
    // In single-pane and expanded mode the chat trigger is hidden until the commit.
    requestAnimationFrame(restoreFocus);
  }, [drawer, g.activeSessionId, setRightPanelOpen, single]);
  // The drawer is non-modal. If keyboard navigation leaves it for a chat
  // control underneath, uncover that control without moving focus back.
  useEffect(() => {
    if (!onWorkspace || !drawer || !showRight || expanded) return;
    const reveal = (event: FocusEvent) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || !target.closest('[data-workspace-pane="chat"]')) return;
      const panel = document.getElementById("workspace-details");
      if (!panel || !(event.relatedTarget instanceof Node) || !panel.contains(event.relatedTarget)) return;
      const r = target.getBoundingClientRect();
      if (!panel.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))) return;
      setDrawerOpen(false);
      setSessionWorkTarget(null);
      sessionWorkOrigin.current = null;
    };
    document.addEventListener("focusin", reveal);
    return () => document.removeEventListener("focusin", reveal);
  }, [drawer, expanded, onWorkspace, sessionWorkOrigin, setDrawerOpen, setSessionWorkTarget, showRight]);

  const toggleRight = useCallback(() => {
    if (showRight) closeRight();
    else if (single) setNarrowPane("details");
    else if (drawer) setDrawerOpen(true);
    else setRightPanelOpen(!rightPanelOpen);
  }, [closeRight, drawer, rightPanelOpen, setRightPanelOpen, showRight, single]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!onWorkspace || e.defaultPrevented) return;
      if (e.key === "Escape" && (drawer || single) && showRight && !expanded) {
        const right = document.getElementById("workspace-details");
        if (e.target instanceof Node && right?.contains(e.target)) {
          e.preventDefault();
          closeRight();
        }
      }
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key === "\\") {
        e.preventDefault();
        if (focused) setFocusMode(false);
        else toggleRight();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [closeRight, drawer, expanded, focused, onWorkspace, showRight, single, toggleRight]);

  return {
    rightPanelOpen, setRightPanelOpen,
    detailsToggleRef, narrowChatRef,
    sessionWorkTarget, sessionWorkOrigin,
    openSessionWork, completeSessionWorkReveal,
    closeRight, toggleRight,
  };
}
