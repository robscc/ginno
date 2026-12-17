import { expect, it } from "vitest";
import { OPEN_SCROLL_GRACE_MS, scrollClosesMenu } from "./contextMenuScroll";

function fakeTarget(insideMenu: boolean) {
  // Minimal stand-in: only `closest` is consulted by the rule.
  return {
    closest: (selector: string) => (insideMenu && selector === '[role="menu"]' ? {} : null),
  } as unknown as Element;
}

function scrollEvent(insideMenu = false) {
  const target = fakeTarget(insideMenu);
  return { target, type: "scroll" } as unknown as Event & { target: Element };
}

it("ignores the browser's own reveal-scroll right after the menu opens", () => {
  const opened = 1_000;
  expect(scrollClosesMenu(scrollEvent(), opened, opened + 15)).toBe(false);
  expect(scrollClosesMenu(scrollEvent(), opened, opened + OPEN_SCROLL_GRACE_MS - 1)).toBe(false);
});

it("closes on a user scroll once the grace window is over", () => {
  const opened = 1_000;
  expect(scrollClosesMenu(scrollEvent(), opened, opened + OPEN_SCROLL_GRACE_MS)).toBe(true);
  expect(scrollClosesMenu(scrollEvent(), opened, opened + 5_000)).toBe(true);
});

it("never closes because the menu scrolled internally", () => {
  const opened = 1_000;
  expect(scrollClosesMenu(scrollEvent(true), opened, opened + 5_000)).toBe(false);
});

it("closes when the scroll target has no element API (e.g. the document)", () => {
  const opened = 1_000;
  const event = { target: { nodeType: 9 }, type: "scroll" } as unknown as Event;
  expect(scrollClosesMenu(event, opened, opened + 5_000)).toBe(true);
  const noTarget = { target: null, type: "scroll" } as unknown as Event;
  expect(scrollClosesMenu(noTarget, opened, opened + 5_000)).toBe(true);
});
