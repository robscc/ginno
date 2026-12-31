import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  disposeBrowserSpaces, forgetBrowserTabs, MAX_BROWSER_TABS, readBrowserTabs,
  rememberBrowserPane, savedPage, saveBrowserTabs, shouldResumeBrowser,
} from "./browserTabs";

const a = "a".repeat(32), b = "b".repeat(32);
const values = new Map<string, string>();
beforeEach(() => {
  values.clear();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  });
});
afterEach(() => { vi.unstubAllGlobals(); disposeBrowserSpaces.clear(); });

describe("desktop browser tabs", () => {
  it("keeps order, duplicate URLs, active index and blank tabs, never live state", () => {
    const page = { title: "需求", url: "https://example.org/docs?id=3#/overview" };
    const live = { ...page, id: 11, agent: true, epoch: 51, continuous: true, cookie: "private" };
    expect(saveBrowserTabs(a, [live, {}, page], 2)).toBe(true);
    expect(readBrowserTabs(a)).toEqual({ tabs: [page, {}, page], active: 2 });
    expect([...values.values()].join("")).not.toMatch(/epoch|agent|private|continuous/);
    expect(readBrowserTabs(b)).toBeUndefined();
    expect(shouldResumeBrowser(a)).toBe(false);
    rememberBrowserPane(a, true);
    expect(shouldResumeBrowser(a)).toBe(true);
    rememberBrowserPane(a, false);
    expect(shouldResumeBrowser(a)).toBe(false);
    expect(readBrowserTabs(a)?.active).toBe(2);
    rememberBrowserPane(a, true);
    saveBrowserTabs(a, [], -1);
    expect(shouldResumeBrowser(a)).toBe(false);
    expect(readBrowserTabs(a)).toBeUndefined();
  });

  it.each(["http://example.org/a", "file:///etc/hosts", "javascript:alert(1)",
    "https://user:pass@example.org/", "https://login.dingtalk.com/", "https://example.org/sso/callback",
    "https://example.org/auth?access_token=secret", "https://example.org/?code=secret",
    "https://example.org/" + "a".repeat(4096)])("discards unsafe or temporary addresses (%#)", address => {
      expect(savedPage(address)).toBeUndefined();
      saveBrowserTabs(a, [{ url: address, title: "secret" }], 0);
      expect(readBrowserTabs(a)?.tabs).toEqual([{}]);
    });

  it("removes temporary params and URL titles and restores a document location", () => {
    const raw = "https://alidocs.dingtalk.com/i/nodes/document?nodeId=45&random=secret#token=secret";
    expect(savedPage(raw, raw)).toEqual({ url: "https://alidocs.dingtalk.com/i/nodes/document?nodeId=45" });
    expect(savedPage("about:blank", "temporary")).toEqual({});
  });

  it("treats stored data as untrusted, including the active index and size", () => {
    saveBrowserTabs(a, [{}], 0);
    const key = [...values.keys()][0];
    values.set(key, JSON.stringify({ tabs: [null, { url: "file:///tmp/private" }], active: -1 }));
    expect(readBrowserTabs(a)).toEqual({ tabs: [{}, {}], active: 0 });
    values.set(key, "{");
    expect(readBrowserTabs(a)).toBeUndefined();
    values.set(key, JSON.stringify({ tabs: Array(MAX_BROWSER_TABS + 1).fill({}) }));
    expect(readBrowserTabs(a)).toBeUndefined();
    expect(saveBrowserTabs("not-a-session", [{}], 0)).toBe(false);
    vi.stubGlobal("localStorage", undefined);
    expect(saveBrowserTabs(a, [{}], 0)).toBe(false);
    expect(readBrowserTabs(a)).toBeUndefined();
  });

  it("forgets only confirmed deletions and closes each live space once", () => {
    saveBrowserTabs(a, [{}], 0);
    saveBrowserTabs(b, [{}], 0);
    rememberBrowserPane(a, true);
    const release = vi.fn();
    disposeBrowserSpaces.set(a, release);
    forgetBrowserTabs([a, a]);
    expect(release).toHaveBeenCalledTimes(1);
    expect(readBrowserTabs(a)).toBeUndefined();
    expect(shouldResumeBrowser(a)).toBe(false);
    expect(readBrowserTabs(b)).toBeDefined();
  });
});
