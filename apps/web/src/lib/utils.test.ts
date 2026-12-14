import { describe, expect, it } from "vitest";
import { uiText } from "../i18n/uiText";
import { cn, greeting, greetingKey, landingGreeting } from "./utils";

describe("cn (clsx + tailwind-merge)", () => {
  it("joins classes", () => {
    expect(cn("a", "b")).toBe("a b");
  });

  it("lets later utilities win on conflicts", () => {
    expect(cn("p-2", "p-4")).toBe("p-4");
    expect(cn("text-red-500", "text-blue-500")).toBe("text-blue-500");
  });

  it("skips falsy inputs", () => {
    expect(cn("px-2", false && "py-2", undefined, null)).toBe("px-2");
  });

  it("returns empty string for no input", () => {
    expect(cn()).toBe("");
  });
});

describe("landing greeting", () => {
  it("buckets the hour at 6, 12 and 18", () => {
    expect([0, 5, 6, 11, 12, 17, 18, 23].map(greetingKey)).toEqual([
      "lateNight", "lateNight", "morning", "morning", "afternoon", "afternoon", "evening", "evening",
    ]);
  });

  it("is clock-free before mounting and follows the clock after", () => {
    const first = landingGreeting(null);
    expect(first).toBe(uiText("greeting.plain"));
    for (const part of ["lateNight", "morning", "afternoon", "evening"] as const) expect(first).not.toContain(uiText(`greeting.${part}`));
    expect(landingGreeting(15)).toBe(greeting(15));
    expect([2, 9, 15, 21].map(landingGreeting)).toEqual([
      greeting(2), greeting(9), greeting(15), greeting(21),
    ]);
    expect(new Set([2, 9, 15, 21].map(landingGreeting)).size).toBe(4);
  });
});
