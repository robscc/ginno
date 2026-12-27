"use client";

// 自 MemorySettings.tsx 拆出的记忆设置展示件：KPI 卡、趋势 sparkline 行、
// 草稿状态药丸，以及时间格式化（fmtWhen / ageDays）。props 与拆分前一致。
import type React from "react";
import { useTranslations } from "next-intl";
import type { MemoryDraftSummary } from "@/lib/types";

const nf = new Intl.NumberFormat();

export function fmtWhen(ts?: number | null): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString(undefined, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function ageDays(ts?: number | null): number {
  if (!ts) return 0;
  return Math.max(0, Math.floor((Date.now() / 1000 - ts) / 86400));
}

export function Kpi({
  label,
  value,
  sub,
  alert,
}: {
  label: React.ReactNode;
  value: React.ReactNode;
  sub: React.ReactNode;
  alert?: boolean;
}) {
  return (
    <div
      className={`rounded-xl border bg-card px-4 py-3.5 ${
        alert ? "border-red/40" : "border-line"
      }`}
    >
      <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted">{label}</div>
      <div
        className={`mt-1.5 text-2xl font-semibold tracking-tight tabular-nums ${
          alert ? "text-red" : ""
        }`}
      >
        {value}
      </div>
      <div className="mt-1 text-[11.5px] text-faint">{sub}</div>
    </div>
  );
}

/** Sparkline with a dashed reference line (threshold / budget), drawn to scale. */
export function TrendRow({
  label,
  values,
  ceiling,
  ceilingLabel,
  color,
}: {
  label: string;
  values: number[];
  ceiling: number;
  ceilingLabel: string;
  color: string;
}) {
  const n = values.length;
  const max = Math.max(ceiling || 0, ...values, 1);
  const W = 100;
  const H = 32;
  const pts = values
    .map((v, i) => `${(i / Math.max(n - 1, 1)) * W},${H - (v / max) * H}`)
    .join(" ");
  const ceilY = H - ((ceiling || 0) / max) * H;
  const last = values[n - 1] ?? 0;
  return (
    <div>
      <div className="flex items-baseline justify-between text-[11px]">
        <span className="text-faint">{label}</span>
        <span className="tabular-nums text-muted">
          {nf.format(last)} · {ceilingLabel}
        </span>
      </div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="mt-1 h-8 w-full"
        role="img"
        aria-label={`${label}: ${last}`}
      >
        {ceiling > 0 && (
          <line
            x1="0"
            x2={W}
            y1={ceilY}
            y2={ceilY}
            stroke="#34343f"
            strokeWidth="1"
            strokeDasharray="2 2"
            vectorEffect="non-scaling-stroke"
          />
        )}
        <polyline
          points={pts}
          fill="none"
          stroke={color}
          strokeWidth="1.5"
          strokeLinejoin="round"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
    </div>
  );
}

export function StatusPill({ status }: { status: MemoryDraftSummary["status"] }) {
  const t = useTranslations("settings.memory");
  const cls =
    status === "pending"
      ? "bg-yellow/15 text-yellow"
      : status === "applied"
        ? "bg-green/15 text-green"
        : status === "expired"
          ? "bg-red/15 text-red"
          : "bg-white/5 text-faint";
  return (
    <span className={`pill ${cls}`}>
      {t(
        status === "pending"
          ? "statusPending"
          : status === "applied"
            ? "statusApplied"
            : status === "expired"
              ? "statusExpired"
              : "statusDiscarded",
      )}
    </span>
  );
}
