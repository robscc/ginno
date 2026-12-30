import { createTranslator } from "next-intl";
import { describe, expect, it } from "vitest";
import en from "../../../messages/en/settings.json";
import zh from "../../../messages/zh-CN/settings.json";
import { isPreferenceInteger, subagentConcurrency } from "./numberPreferences";

describe("subagent concurrency", () => {
  it("keeps the default and accepts the full integer range", () => {
    expect(subagentConcurrency.defaultValue).toBe(5);
    for (let n = 1; n <= 128; n++) {
      expect(isPreferenceInteger(n, subagentConcurrency)).toBe(true);
    }
  });

  it.each([0, 129, 12.5, NaN, undefined, "128"])("rejects %s", (value) => {
    expect(isPreferenceInteger(value, subagentConcurrency)).toBe(false);
  });

  it.each([["en", en], ["zh-CN", zh]] as const)("renders the range in %s", (locale, messages) => {
    const t = createTranslator({ locale, messages });
    expect(t("settings.general.subHelp", subagentConcurrency)).toContain("1–128");
    expect(t("settings.preferenceSave.integerRange", subagentConcurrency)).toMatch(/1.*128/);
  });
});
