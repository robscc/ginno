import { describe, expect, it } from "vitest";
import { resolveInitialGroupView } from "./sidebarViewPrefs";

describe("resolveInitialGroupView (P01-05)", () => {
  it("首装（无存储、无会话）默认智能体视图", () => {
    expect(resolveInitialGroupView(null, false)).toBe("agent");
  });
  it("老用户未存偏好时保留原时间视图", () => {
    expect(resolveInitialGroupView(null, true)).toBe("time");
  });
  it("升级保留已存选择（含旧版项目视图），重启恢复", () => {
    expect(resolveInitialGroupView("project", true)).toBe("project");
    expect(resolveInitialGroupView("time", true)).toBe("time");
    expect(resolveInitialGroupView("agent", true)).toBe("agent");
  });
  it("损坏的存储值不当真", () => {
    expect(resolveInitialGroupView("bogus", true)).toBe("time");
    expect(resolveInitialGroupView("bogus", false)).toBe("agent");
  });
});
