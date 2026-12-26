"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { PANEL_WIDTH_MIN } from "@/lib/store/useRightPanel";
import { nextRightPanelWidth } from "@/lib/rightPanelWidthDrag";

export type RightPanelDragOptions = {
  /** Committed width from the store (AppShell already clamps it to the workspace). */
  width: number;
  /** Current workspace ceiling for this tab. */
  maxWidth: number;
  /** Active tab; a tab switch aborts any in-flight drag without committing. */
  tab: string;
  /** Persist the final width once, after the drag ends. */
  onCommit: (width: number) => void;
};

export type RightPanelDrag = {
  /** Local preview width while dragging; null when the committed prop is authoritative. */
  dragWidth: number | null;
  /** Width to render right now (local preview during a drag, prop otherwise). */
  displayWidth: number;
  onDragStart: () => void;
  onDrag: (delta: number) => void;
  onDragEnd: () => void;
  onDragCancel: () => void;
  onReset: (defaultWidth: number) => void;
};

/**
 * PERF-10A: keep right-panel resizing local while the pointer is down.
 *
 * Pointer moves only update a local preview (coalesced to one React update per
 * animation frame). The global store is written once in `onDragEnd` with the
 * final clamped width, so dragging no longer broadcasts through the app shell
 * on every pointermove. Keyboard steps and double-click reset have no drag
 * transaction and commit immediately.
 */
export function useRightPanelDrag({
  width,
  maxWidth,
  tab,
  onCommit,
}: RightPanelDragOptions): RightPanelDrag {
  const [dragWidth, setDragWidth] = useState<number | null>(null);
  const dragWidthRef = useRef<number | null>(null);
  const rafRef = useRef<number | null>(null);
  const draggingRef = useRef(false);
  const widthRef = useRef(width);
  const maxWidthRef = useRef(maxWidth);
  const onCommitRef = useRef(onCommit);
  const mountedRef = useRef(true);
  const tabRef = useRef(tab);

  widthRef.current = width;
  maxWidthRef.current = maxWidth;
  onCommitRef.current = onCommit;

  const cancelFrame = useCallback(() => {
    if (rafRef.current != null) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
  }, []);

  // A committed width (drag end / keyboard / reset / window resize) supersedes
  // the local preview. Ignore prop changes while a pointer drag is live so a
  // window resize cannot yank the panel out from under the pointer.
  useEffect(() => {
    if (draggingRef.current) return;
    dragWidthRef.current = null;
    setDragWidth(null);
  }, [width]);

  // Switching tabs aborts the in-flight drag; the next tab renders at its own
  // remembered width and nothing is committed to the tab we left.
  useEffect(() => {
    if (tabRef.current === tab) return;
    tabRef.current = tab;
    draggingRef.current = false;
    cancelFrame();
    dragWidthRef.current = null;
    if (mountedRef.current) setDragWidth(null);
  }, [tab, cancelFrame]);

  // Unmount: drop any pending frame and never commit a half-finished drag.
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      draggingRef.current = false;
      cancelFrame();
      dragWidthRef.current = null;
    };
  }, [cancelFrame]);

  const onDragStart = useCallback(() => {
    cancelFrame();
    draggingRef.current = true;
    // Start from what is on screen (prop, or a just-committed local width).
    dragWidthRef.current = dragWidthRef.current ?? widthRef.current;
  }, [cancelFrame]);

  const onDrag = useCallback((delta: number) => {
    if (!delta) return;
    const base = dragWidthRef.current ?? widthRef.current;
    const next = nextRightPanelWidth(base, delta, PANEL_WIDTH_MIN, maxWidthRef.current);
    if (next === base) return;
    dragWidthRef.current = next;
    if (!draggingRef.current) {
      // Keyboard step: there is no drag transaction, so commit immediately.
      if (mountedRef.current) setDragWidth(next);
      onCommitRef.current(next);
      return;
    }
    if (rafRef.current != null) return;
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = null;
      const latest = dragWidthRef.current;
      if (mountedRef.current && latest != null) setDragWidth(latest);
    });
  }, []);

  const onDragEnd = useCallback(() => {
    if (!draggingRef.current) return;
    draggingRef.current = false;
    cancelFrame();
    const final = dragWidthRef.current ?? widthRef.current;
    dragWidthRef.current = null;
    if (final === widthRef.current) {
      if (mountedRef.current) setDragWidth(null);
      return;
    }
    if (mountedRef.current) setDragWidth(final);
    onCommitRef.current(final);
  }, [cancelFrame]);

  const onDragCancel = useCallback(() => {
    draggingRef.current = false;
    cancelFrame();
    dragWidthRef.current = null;
    if (mountedRef.current) setDragWidth(null);
  }, [cancelFrame]);

  const onReset = useCallback((defaultWidth: number) => {
    draggingRef.current = false;
    cancelFrame();
    dragWidthRef.current = null;
    if (mountedRef.current) setDragWidth(null);
    onCommitRef.current(defaultWidth);
  }, [cancelFrame]);

  return {
    dragWidth,
    displayWidth: dragWidth ?? width,
    onDragStart,
    onDrag,
    onDragEnd,
    onDragCancel,
    onReset,
  };
}
