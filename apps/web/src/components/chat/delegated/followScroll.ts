"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";

// Static rendering (vitest markup tests) cannot run layout effects; the browser can.
const useIsomorphicLayoutEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;

// Scroll-follow policy for the observe window: follow new content only while the
// user sits at the bottom; otherwise keep the reading position and raise a
// "new messages" pill. The math is pure so it is pinned in followScroll.test.ts.

export const FOLLOW_THRESHOLD_PX = 64;

export interface ScrollBox { scrollTop: number; scrollHeight: number; clientHeight: number }

/** Anything with a viewport rect: DOM elements in the app, plain fakes in tests. */
export interface RectBox { getBoundingClientRect(): { top: number; bottom: number } }

export function distanceFromBottom(box: ScrollBox) {
  return Math.max(0, box.scrollHeight - box.scrollTop - box.clientHeight);
}

export function isNearBottom(box: ScrollBox, threshold = FOLLOW_THRESHOLD_PX) {
  return distanceFromBottom(box) <= threshold;
}

/** The first row whose bottom edge is below the viewport top is the reading anchor. */
export function pickAnchor<Row extends RectBox>(rows: readonly Row[], viewportTop: number) {
  for (const row of rows) if (row.getBoundingClientRect().bottom > viewportTop + 1) return row;
  return rows.length ? rows[rows.length - 1] : undefined;
}

/** Scroll delta that keeps `anchor` at the same distance from the viewport top. */
export function anchorDelta(anchorTop: number, viewportTop: number, offset: number) {
  return anchorTop - viewportTop - offset;
}

/** Whether the flow should follow new content. Never follows before the first frame. */
export function shouldFollow(previousKey: number | undefined, key: number, pinned: boolean) {
  return previousKey !== undefined && previousKey !== key && pinned;
}

export function useFollowScroll(key: number) {
  const scroll = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const mounted = useRef(false);
  const previousKey = useRef<number | undefined>(undefined);
  const anchor = useRef<{ element: RectBox & Element; offset: number } | null>(null);
  const [unread, setUnread] = useState(0);

  // Runs after every commit. Layout effects see the new DOM, so the anchor used to
  // protect a reading position is the one captured at the end of the *previous*
  // commit; it is re-captured here for the next update.
  useIsomorphicLayoutEffect(() => {
    const box = scroll.current;
    if (!box) return;
    const first = !mounted.current;
    mounted.current = true;
    const keyChanged = previousKey.current !== key;
    if (first) {
      // A chat opens on its latest message; a source jump (panel effect) runs after this.
      box.scrollTop = box.scrollHeight;
    } else if (keyChanged) {
      if (shouldFollow(previousKey.current, key, pinned.current)) box.scrollTop = box.scrollHeight;
      else {
        const held = anchor.current;
        if (held?.element.isConnected) {
          const top = box.getBoundingClientRect().top;
          box.scrollTop += anchorDelta(held.element.getBoundingClientRect().top, top, held.offset);
        }
        setUnread((count) => count + 1);
      }
    }
    previousKey.current = key;
    if (pinned.current) { anchor.current = null; return; }
    const top = box.getBoundingClientRect().top;
    const row = pickAnchor(Array.from(box.querySelectorAll("[data-delegated-row]")), top);
    anchor.current = row ? { element: row, offset: row.getBoundingClientRect().top - top } : null;
  });
  return {
    scroll,
    unread,
    onScroll: () => {
      const box = scroll.current;
      if (!box) return;
      const near = isNearBottom(box);
      const was = pinned.current;
      pinned.current = near;
      if (near && !was) setUnread(0);
      // Scrolling does not re-render, so refresh the reading anchor right here.
      if (!near) {
        const top = box.getBoundingClientRect().top;
        const row = pickAnchor(Array.from(box.querySelectorAll("[data-delegated-row]")), top);
        anchor.current = row ? { element: row, offset: row.getBoundingClientRect().top - top } : null;
      }
    },
    jumpToLatest: () => {
      const box = scroll.current;
      if (box) box.scrollTop = box.scrollHeight;
      pinned.current = true;
      setUnread(0);
    },
  };
}

export type FollowScroll = ReturnType<typeof useFollowScroll>;
