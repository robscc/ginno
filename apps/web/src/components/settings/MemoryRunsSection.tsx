"use client";

// 自 MemorySettings.tsx 拆出的「运行历史」表格段：逐次提炼的状态 / 模型 /
// 用量 / 池水位 / 字符数，失败行可显式重试。props 与拆分前一致。
import { useTranslations } from "next-intl";
import type { MemoryRun, MemoryThrottle } from "@/lib/types";
import { fmtWhen } from "./memoryWidgets";

const nf = new Intl.NumberFormat();

export interface MemoryRunsSectionProps {
  runs: MemoryRun[];
  throttle: MemoryThrottle | null;
  busy: boolean;
  runStatus: (s?: string) => string;
  reasonText: (r?: string | null, ttl?: number) => string;
  onRetry: (runId: string) => void | Promise<void>;
}

export function MemoryRunsSection({
  runs,
  throttle,
  busy,
  runStatus,
  reasonText,
  onRetry,
}: MemoryRunsSectionProps) {
  const tc = useTranslations("settings.memory");

  return (
  <section className="min-w-0 rounded-xl border border-line bg-card">
    <header className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5">
      <h3 className="text-[13px] font-semibold">{tc("runsTitle")}</h3>
      <span className="text-[11px] text-faint">{tc("runsHint")}</span>
      <div className="flex-1" />
      <span className="pill bg-white/5 text-muted">{tc("runsUsageChip")}</span>
    </header>
    <div className="overflow-x-auto">
      <table className="w-full min-w-[760px] border-collapse">
        <thead>
          <tr>
            {(["time", "trigger", "status", "model", "duration", "input", "output", "pool", "chars"] as const).map(
              (h, i) => (
                <th
                  key={h}
                  className={`whitespace-nowrap border-b border-line px-3 py-2 text-[11px] font-semibold tracking-wide text-faint ${
                    i >= 4 ? "text-right" : "text-left"
                  }`}
                >
                  {tc(`th.${h}`)}
                </th>
              ),
            )}
          </tr>
        </thead>
        <tbody className="selectable">
          {runs.length === 0 && (
            <tr>
              <td colSpan={9} className="px-3 py-8 text-center text-xs text-faint">
                {tc("noRuns")}
              </td>
            </tr>
          )}
          {runs.map((r, i) => (
            <tr key={`${r.ts}-${i}`} className="border-b border-white/5 last:border-b-0 hover:bg-white/5">
              <td className="whitespace-nowrap px-3 py-2 text-[12.5px] tabular-nums text-faint">
                {fmtWhen(r.ts)}
              </td>
              <td className="whitespace-nowrap px-3 py-2 text-[12.5px] text-muted">{r.trigger || "—"}</td>
              <td className="whitespace-nowrap px-3 py-2 text-[12.5px]">
                <span className="inline-flex items-center gap-1.5">
                  <i
                    className={`inline-block h-1.5 w-1.5 rounded-full ${
                      r.status === "failed"
                        ? "bg-red"
                        : r.status === "skipped"
                          ? "bg-faint"
                          : "bg-violet"
                    }`}
                  />
                  <span className={r.status === "failed" ? "text-red" : "text-muted"}>
                    {runStatus(r.status)}
                  </span>
                  {r.reason && (
                    <span className="text-[11px] text-faint">· {reasonText(r.reason)}</span>
                  )}
                  {r.status === "failed" && (
                    <button
                      onClick={() => onRetry(r.run_id || String(r.ts))}
                      disabled={busy}
                      className="ml-1 whitespace-nowrap rounded border border-line px-1.5 py-0.5 text-[10.5px] text-muted hover:bg-card2 hover:text-txt disabled:opacity-50"
                    >
                      {tc("retry")}
                    </button>
                  )}
                </span>
              </td>
              <td className="whitespace-nowrap px-3 py-2 text-[12.5px] text-muted">{r.model || "—"}</td>
              <td className="px-3 py-2 text-right text-[12.5px] tabular-nums text-muted">
                {r.duration_ms != null ? `${(r.duration_ms / 1000).toFixed(1)}s` : "—"}
              </td>
              <td className="px-3 py-2 text-right text-[12.5px] tabular-nums text-muted">
                {r.input_tokens ? nf.format(r.input_tokens) : "—"}
              </td>
              <td className="px-3 py-2 text-right text-[12.5px] tabular-nums text-muted">
                {r.output_tokens ? nf.format(r.output_tokens) : "—"}
              </td>
              <td className="px-3 py-2 text-right text-[12.5px] tabular-nums text-muted">
                {r.pool_entries ?? "—"}
              </td>
              <td className="px-3 py-2 text-right text-[12.5px] tabular-nums text-muted">
                {r.chars ? `${nf.format(r.chars)}` : "—"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    <div className="flex flex-wrap items-center gap-x-3 border-t border-line px-4 py-2.5 text-[11px] text-faint">
      <span>{tc("runsFoot")}</span>
      <span className={throttle?.active ? "text-yellow" : "text-faint"}>
        {throttle?.active
          ? tc("throttle", { time: fmtWhen(throttle.until).slice(-5) })
          : tc("throttleIdle")}
      </span>
    </div>
  </section>
  );
}
