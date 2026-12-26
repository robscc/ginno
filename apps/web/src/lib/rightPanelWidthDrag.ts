/**
 * Right-panel width math shared by the resize handle and the drag hook.
 *
 * The handle sits on the panel's LEFT edge, so a rightward pointer delta
 * (positive) makes the panel narrower: next = current - delta.
 */
export function clampRightPanelWidth(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function nextRightPanelWidth(
  current: number,
  delta: number,
  min: number,
  max: number,
): number {
  return clampRightPanelWidth(current - delta, min, max);
}
