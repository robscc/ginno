import { describe, expect, it } from "vitest";
import type { ProductUsageReport } from "@/lib/api/misc";
import { defaultTab, getGroup, isValidSub, LEGACY_REDIRECT } from "../settingsGroups";
import { average, rankedSources, trend } from "./productStats";

const report: ProductUsageReport = {
  days: 7, from_date: "2024-12-26", to_date: "2025-01-01",
  totals: { active_days: 2, sessions: 2, turns: 5, requests: 24 },
  daily: [
    { date: "2024-12-31", sessions: 1, turns: 3, requests: 3 },
    { date: "2025-01-01", sessions: 2, turns: 2, requests: 21 },
  ],
  sources: [
    { source: "task", active_days: 1, requests: 48 },
    { source: "chat", active_days: 2, requests: 24 },
    { source: "goal", active_days: 2, requests: 30 },
    { source: "btw", active_days: 0, requests: 0 },
  ],
};

describe("product usage", () => {
  it("keeps usage as the default and next to product usage", () => {
    const group = getGroup("data")!;
    expect(defaultTab(group)).toBe("usage");
    expect(LEGACY_REDIRECT.usage).toBe("/settings/data/usage");
    expect(group.tabs[1].id).toBe("product-usage");
    expect(isValidSub(group, "product-usage")).toBe(true);
  });
  it("uses the first peak of each metric and a nonzero scale", () => {
    expect(trend(report.daily, "requests")).toEqual({ index: 1, peak: 21, ceiling: 40 });
    expect(trend(report.daily, "sessions").index).toBe(1);
    expect(trend(report.daily, "turns").index).toBe(0);
    expect(trend(report.daily.map(d => ({ ...d, turns: 0 })), "turns")).toEqual({ index: 0, peak: 0, ceiling: 4 });
  });
  it("uses active days and turns as denominators", () => {
    expect(average(5, 2)).toBe("2.5");
    expect(average(24, 5)).toBe("4.8");
    expect(average(1, 0)).toBe("—");
  });
  it("ranks without mutating data and normalizes each scale separately", () => {
    const rows = rankedSources(report, "active_days");
    expect(rows.map(r => r.source)).toEqual(["goal", "chat", "task"]);
    expect(rows[0].percent).toBeCloseTo(200 / 7);
    expect(rankedSources(report, "requests").map(r => r.percent)).toEqual([100, 62.5, 50]);
    expect(report.sources[0].source).toBe("task");
    expect(rankedSources({ ...report, sources: [] }, "requests")).toEqual([]);
  });
});
