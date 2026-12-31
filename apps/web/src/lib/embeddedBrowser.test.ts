import { describe, expect, it, vi } from "vitest";
import { pendingBrowserReturn, registerBrowserReturn, subscribeBrowserReturn } from "./embeddedBrowser";

const wait = (sid: string, tabId = 1) => ({ sid, tabId, revision: "r1", resume: vi.fn() });

describe("浏览器工具栏的交回入口", () => {
  it("仅在等待的会话、标签和浏览器配置均匹配时出现", () => {
    const a = wait("one"), b = wait("two");
    expect(pendingBrowserReturn(a.sid, 1, "r1")).toBeUndefined();
    const removeA = registerBrowserReturn(a), removeB = registerBrowserReturn(b);
    try {
      expect(pendingBrowserReturn(a.sid, 1, "r1")).toBe(a);
      expect(pendingBrowserReturn(a.sid, 1, "r2")).toBeUndefined();
      expect(pendingBrowserReturn(a.sid, 2, "r1")).toBeUndefined();
      expect(pendingBrowserReturn(a.sid, 1)).toBeUndefined();
      expect(pendingBrowserReturn(b.sid, 1, "r1")).toBe(b);
      expect(a.resume).not.toHaveBeenCalled();
      expect(b.resume).not.toHaveBeenCalled();
    } finally { removeA(); removeB(); }
    expect(pendingBrowserReturn(a.sid, 1, "r1")).toBeUndefined();
  });

  it("旧卡片的清理不会撤下新请求，结束后不残留", () => {
    const notify = vi.fn();
    const stop = subscribeBrowserReturn(notify);
    const latest = wait("chat", 2);
    const old = registerBrowserReturn(wait("chat"));
    const done = registerBrowserReturn(latest);
    try {
      old();
      expect(pendingBrowserReturn("chat", 1, "r1")).toBeUndefined();
      expect(pendingBrowserReturn("chat", 2, "r1")).toBe(latest);
      expect(notify).toHaveBeenCalledTimes(2);
    } finally { stop(); done(); }
    expect(pendingBrowserReturn("chat", 2, "r1")).toBeUndefined();
    expect(notify).toHaveBeenCalledTimes(2);
  });
});
