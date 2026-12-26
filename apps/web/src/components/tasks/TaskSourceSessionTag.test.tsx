// TaskSourceSessionTag：来源会话 chip 的渲染态 + 点击派发 ginno:open-session。
//
// 浏览器层交互（真实页面跳转）由 packaged UI e2e
// test_packaged_ui_task_source_session.py 覆盖；这里钉住三态渲染与事件 detail。

import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { TaskSourceSessionTag, openTaskSession } from "./TaskSourceSessionTag";
import type { Tr } from "@/lib/taskCenter";

const tr: Tr = (key, values) => (values ? `${key}:${JSON.stringify(values)}` : key);
const OK = { id: "7978b0aa11", title: "开发助手 · 托盘指标", available: true, archived: false };

describe("TaskSourceSessionTag", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("正常会话：渲染为可点 button，带 data-session-id 与完整 aria-label", () => {
    const html = renderToStaticMarkup(<TaskSourceSessionTag session={OK} tr={tr} />);
    expect(html).toContain("<button");
    expect(html).toContain('data-session-id="7978b0aa11"');
    expect(html).toContain('data-session-state="ok"');
    expect(html).toContain("开发助手 · 托盘指标");
    expect(html).toContain("openSession:");
  });

  it("已删除会话：灰显不可点（非 button + aria-disabled），不派发事件", () => {
    const html = renderToStaticMarkup(
      <TaskSourceSessionTag session={{ ...OK, available: false, title: "" }} tr={tr} />,
    );
    expect(html).not.toContain("<button");
    expect(html).toContain('aria-disabled="true"');
    expect(html).toContain('data-session-state="missing"');
    expect(html).toContain("sessionMissing");
  });

  it("无来源会话：默认不渲染；showEmpty 时灰显「无来源会话」", () => {
    expect(renderToStaticMarkup(<TaskSourceSessionTag session={null} tr={tr} />)).toBe("");
    const html = renderToStaticMarkup(<TaskSourceSessionTag session={null} tr={tr} showEmpty />);
    expect(html).toContain('data-session-state="none"');
    expect(html).toContain("noSession");
  });

  it("已归档会话：仍可点，带归档说明（sr-only）", () => {
    const html = renderToStaticMarkup(
      <TaskSourceSessionTag session={{ ...OK, archived: true }} tr={tr} />,
    );
    expect(html).toContain("<button");
    expect(html).toContain('data-session-state="archived"');
    expect(html).toContain("sessionArchived");
  });

  it("openTaskSession 派发 ginno:open-session 且 detail.id 正确", () => {
    const dispatchEvent = vi.fn();
    vi.stubGlobal("window", { dispatchEvent });
    openTaskSession("sid-42");
    expect(dispatchEvent).toHaveBeenCalledTimes(1);
    const ev = dispatchEvent.mock.calls[0][0] as CustomEvent<{ id: string }>;
    expect(ev.type).toBe("ginno:open-session");
    expect(ev.detail).toEqual({ id: "sid-42" });
    // 空 id 不派发
    openTaskSession("");
    expect(dispatchEvent).toHaveBeenCalledTimes(1);
  });
});
