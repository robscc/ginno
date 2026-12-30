import type { ProductUsageReport } from "@/lib/api/misc";

export type Metric = "turns" | "sessions" | "requests";
export type SortKey = "active_days" | "requests";

export function average(total: number, count: number) {
  return count ? (total / count).toFixed(1) : "—";
}

export function trend(daily: ProductUsageReport["daily"], metric: Metric) {
  const values = daily.map(day => day[metric]);
  const peak = Math.max(0, ...values);
  return { peak, index: values.indexOf(peak), ceiling: Math.ceil(peak / 20) * 20 || 4 };
}

export function rankedSources(report: ProductUsageReport, sort: SortKey) {
  const rows = report.sources.filter(row => row.requests > 0)
    .sort((a, b) => b[sort] - a[sort] || b.requests - a.requests);
  const max = sort === "active_days" ? report.days : rows[0]?.requests;
  return rows.map(row => ({ ...row, percent: max ? 100 * row[sort] / max : 0 }));
}
