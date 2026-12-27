// theme 单测：agent 配色的查表与兜底。
// 零 DOM、仅 type import，node 环境直测。本文件补齐全部分支并固化原型链 quirk。

import { describe, expect, it } from "vitest";
import { AGENT_HEX, agentHex } from "@/lib/theme";

describe("AGENT_HEX / agentHex", () => {
  it("正典 8 色表逐值核对", () => {
    expect(AGENT_HEX).toEqual({
      blue: "#3b82f6",
      orange: "#f97316",
      green: "#22c55e",
      violet: "#8b5cf6",
      indigo: "#6366f1",
      red: "#ef4444",
      cyan: "#0e9aad",
      brown: "#aa6c43",
    });
  });

  it("已知颜色名返回对应 hex", () => {
    for (const [name, hex] of Object.entries(AGENT_HEX)) {
      expect(agentHex(name), name).toBe(hex);
    }
  });

  it("undefined / 空串 / 未知名 → 兜底 indigo", () => {
    expect(agentHex()).toBe("#6366f1");
    expect(agentHex(undefined)).toBe("#6366f1");
    expect(agentHex("")).toBe("#6366f1");
    expect(agentHex("teal")).toBe("#6366f1");
    expect(agentHex("BLUE")).toBe("#6366f1"); // 大小写敏感，未命中即兜底
    expect(agentHex(null as unknown as string)).toBe("#6366f1");
  });

  it("quirk：原型链键穿透查表——agentHex(\"toString\") 返回函数而非兜底色", () => {
    // AGENT_HEX 是普通对象字面量，(color && AGENT_HEX[color]) || indigo
    // 对继承键取到 truthy 的 Object.prototype.toString → 不兜底。
    // 颜色名来自用户/模型输入，理论上可出现这类值。缺陷已报告，固化现状。
    expect(agentHex("toString")).toBe(Object.prototype.toString);
    expect(typeof agentHex("toString")).toBe("function");
    expect(agentHex("constructor")).toBe(Object);
  });
});
