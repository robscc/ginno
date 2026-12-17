// Scroll-close rule shared by SessionContextMenu (unit-tested, DOM-free).

/** Right after a context menu opens the browser may scroll the anchor's container by itself:
 *  the right-click focuses the row button and the browser reveals it (`scrollIntoView` on focus).
 *  That scroll is not the user scrolling, so it must not close the menu. */
export const OPEN_SCROLL_GRACE_MS = 300;

/** True when a captured `scroll` event should close a menu opened at `openedAt`. */
export function scrollClosesMenu(event: Event, openedAt: number, now: number): boolean {
  if (now - openedAt < OPEN_SCROLL_GRACE_MS) return false;
  // Scroll containers inside the menu itself never close it (a tall menu scrolls internally).
  const target = event.target as { closest?: (selector: string) => unknown } | null;
  if (typeof target?.closest === "function" && target.closest('[role="menu"]')) return false;
  return true;
}
