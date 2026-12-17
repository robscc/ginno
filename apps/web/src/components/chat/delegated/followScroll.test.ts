import { describe, expect, it } from "vitest";
import { anchorDelta, distanceFromBottom, isNearBottom, pickAnchor, shouldFollow } from "./followScroll";

function box(top: number, height = 100) {
  return { getBoundingClientRect: () => ({ top, bottom: top + height }) };
}

describe("observe-window scroll follow", () => {
  it("follows only when the user is within the threshold of the bottom", () => {
    expect(isNearBottom({ scrollTop: 900, scrollHeight: 1000, clientHeight: 300 })).toBe(true);
    expect(isNearBottom({ scrollTop: 636, scrollHeight: 1000, clientHeight: 300 })).toBe(true);
    expect(isNearBottom({ scrollTop: 500, scrollHeight: 1000, clientHeight: 300 })).toBe(false);
    expect(distanceFromBottom({ scrollTop: 1200, scrollHeight: 1000, clientHeight: 300 })).toBe(0);
    expect(isNearBottom({ scrollTop: 0, scrollHeight: 1000, clientHeight: 300 }, 1000)).toBe(true);
  });

  it("does not follow on the first frame or when nothing new arrived", () => {
    expect(shouldFollow(undefined, 3, true)).toBe(false);
    expect(shouldFollow(3, 3, true)).toBe(false);
    expect(shouldFollow(2, 3, true)).toBe(true);
    expect(shouldFollow(2, 3, false)).toBe(false);
  });

  it("keeps the row the user is reading at the same distance from the viewport top", () => {
    const rows = [box(-400), box(-100, 80), box(20, 60), box(400, 60)];
    expect(pickAnchor(rows, 0)).toBe(rows[2]);
    const last = [box(-50, 10), box(300)];
    expect(pickAnchor(last, 0)).toBe(last[1]);
    expect(pickAnchor([], 0)).toBeUndefined();
    // The anchor moved down by 120px after new rows were inserted above it.
    const anchor = rows[2];
    const before = anchorDelta(20, 0, 20);
    const after = anchorDelta(140, 0, 20);
    expect(after - before).toBe(120);
  });
});
