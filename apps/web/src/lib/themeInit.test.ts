import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readThemePreference, setThemePreference, THEME_KEY, watchTheme } from "./themeInit";

let storage: Map<string, string>;
let system: EventTarget & { matches: boolean };
let browser: EventTarget & { matchMedia: ReturnType<typeof vi.fn> };
let classes: Set<string>;
let stop: (() => void) | undefined;

function systemTheme(light: boolean) {
  system.matches = light;
  system.dispatchEvent(new Event("change"));
}

function storageChanged() {
  browser.dispatchEvent(Object.assign(new Event("storage"), { key: THEME_KEY }));
}

beforeEach(() => {
  storage = new Map();
  system = Object.assign(new EventTarget(), { matches: false });
  browser = Object.assign(new EventTarget(), { matchMedia: vi.fn(() => system) });
  classes = new Set();
  vi.stubGlobal("window", browser);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
  });
  vi.stubGlobal("document", { documentElement: { classList: {
    toggle: (name: string, present: boolean) => present ? classes.add(name) : classes.delete(name),
  } } });
});

afterEach(() => {
  storageChanged();
  stop?.();
  stop = undefined;
  vi.unstubAllGlobals();
});

describe("theme preference", () => {
  it.each([undefined, "system", "invalid"])("follows the system for %s and reacts without writing storage", (stored) => {
    if (stored !== undefined) storage.set(THEME_KEY, stored);
    systemTheme(true);
    stop = watchTheme();
    expect(readThemePreference()).toBe("system");
    expect(classes.has("light")).toBe(true);
    systemTheme(false);
    expect(classes.has("light")).toBe(false);
    expect(storage.get(THEME_KEY)).toBe(stored);
  });

  it("honors a legacy manual selection until the user returns to system mode", () => {
    storage.set(THEME_KEY, "light");
    stop = watchTheme();
    expect(classes.has("light")).toBe(true);
    setThemePreference("dark");
    systemTheme(true);
    expect(classes.has("light")).toBe(false);
    expect(storage.get(THEME_KEY)).toBe("dark");
    setThemePreference("system");
    expect(storage.get(THEME_KEY)).toBe("system");
    expect(classes.has("light")).toBe(true);
    systemTheme(false);
    expect(classes.has("light")).toBe(false);
  });

  it("restores the pixel skin, keeps its light palette and removes it when switching", () => {
    storage.set(THEME_KEY, "pixel-desktop");
    stop = watchTheme();
    expect(classes).toEqual(new Set(["light", "pixel-desktop"]));
    systemTheme(true);
    systemTheme(false);
    expect(classes).toEqual(new Set(["light", "pixel-desktop"]));
    setThemePreference("light");
    expect(classes).toEqual(new Set(["light"]));
    setThemePreference("pixel-desktop");
    expect(storage.get(THEME_KEY)).toBe("pixel-desktop");
    storage.set(THEME_KEY, "system");
    storageChanged();
    expect(classes.size).toBe(0);
  });

  it("syncs changes from another window and stops listening on cleanup", () => {
    stop = watchTheme();
    setThemePreference("dark");
    storage.set(THEME_KEY, "light");
    storageChanged();
    expect(classes.has("light")).toBe(true);
    stop();
    stop = undefined;
    storage.set(THEME_KEY, "dark");
    storageChanged();
    expect(classes.has("light")).toBe(true);
  });

  it("keeps a manual selection active when storage is unavailable", () => {
    vi.stubGlobal("localStorage", { getItem() { throw new Error("storage disabled"); } });
    stop = watchTheme();
    setThemePreference("light");
    systemTheme(false);
    expect(classes.has("light")).toBe(true);
  });

  it("falls back to dark when the WebView cannot report a system theme", () => {
    browser.matchMedia.mockImplementation(() => { throw new Error("no matchMedia"); });
    stop = watchTheme();
    expect(classes.has("light")).toBe(false);
  });
});
