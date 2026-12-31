import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ToolBlock } from "./toolBlocks";

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));

const paused = { code: "REJECTED", dispatched: false, verified: null, reason: "USER_ACTIVE" };
function render(evidence: unknown, name = "browser_read_page", failed = true) {
  return renderToStaticMarkup(<ToolBlock name={name} pending={false} failed={failed}
    content={`[blocked:${name}] USER_ACTIVE`} evidence={evidence} />);
}

describe("浏览器等待与失败的展示", () => {
  it.each(["USER_ACTIVE", "CUA_AUTH_REQUIRED"])("%s 保留回执，默认收起原文", reason => {
    const html = render({ ...paused, reason });
    expect(html).toContain('data-operation-state="waiting"');
    expect(html).toContain('data-action-evidence="REJECTED"');
    expect(html).toContain(`data-pause="${reason}"`);
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toMatch(/-red-|✗|\[blocked:|actionNotice\.rejected/);
  });

  it("不因输出包含 USER_ACTIVE 或不完整回执而淡化真实错误", () => {
    for (const value of [undefined, { ...paused, dispatched: true }, { ...paused, reason: "CUA_DENIED" },
      { ...paused, reason: "PREPARE_DENIED" }, { code: "VERIFY_FAILED", dispatched: true, verified: false }]) {
      expect(render(value)).toContain('data-operation-state="failed"');
      expect(render(value)).toContain("border-red-");
    }
    expect(render(paused, "bash")).toContain('data-operation-state="failed"');
  });

  it("浏览器交接卡仍有操作入口", () => {
    const html = renderToStaticMarkup(<ToolBlock name="browser_handoff" pending content=""
      argsPreview="tabId=1" sessionId="local" />);
    expect(html).toContain('data-operation-state="waiting"');
    expect(html).toContain("browserHandoff.continue");
    expect(html).not.toMatch(/-red-|✗/);
  });
});
