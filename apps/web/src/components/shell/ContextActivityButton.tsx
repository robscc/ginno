"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { X } from "lucide-react";
import { FloatingPane } from "@/components/FloatingPane";
import { markContextActivityRead, useContextActivity, type ContextActivity, type ToolDisclosureStatus } from "@/lib/contextActivity";
import { fmtTokens } from "@/lib/format";
import type { ContextState } from "@/lib/types";

/** Context-window occupancy ring (上下文占用圆环)。SVG 圆环 + 中心百分比：
 * 占用 = 最近一次 LLM 调用的全量 prompt / 会话模型的上下文窗口。
 * 变色分档（2026-11-16 预警口径统一）：优先按 compact_pct（占用 ÷ 自动
 * 压缩阈值）—— ≥85% 琥珀、≥95% 红（阈值点即 100%）；无 threshold 数据
 * 的旧 runtime 回退窗口百分比（70%/90%）。环上以刻度线标出压缩触发点，
 * tooltip 给出精确 token 数与距阈值余量。 */
function OccupancyRing({ ctx, tr }: { ctx: ContextState; tr: ReturnType<typeof useTranslations<"shell">> }) {
  const pct = Math.min(100, Math.max(0, ctx.percent));
  // stroke 几何：r=8, 周长 2πr≈50.27；dashOffset 按 pct 挖空。
  const R = 8;
  const C = 2 * Math.PI * R;
  const hasThreshold =
    typeof ctx.compact_pct === "number" && typeof ctx.threshold === "number" && ctx.threshold > 0;
  const cpct = hasThreshold ? Math.min(999, Math.max(0, ctx.compact_pct!)) : null;
  // 分档：阈值口径优先（85/95），旧数据回退窗口口径（70/90）。
  const warnLevel = hasThreshold
    ? cpct! >= 95
      ? "red"
      : cpct! >= 85
        ? "amber"
        : "ok"
    : pct >= 90
      ? "red"
      : pct >= 70
        ? "amber"
        : "ok";
  const color =
    warnLevel === "red"
      ? "var(--st-error, #ef4444)"
      : warnLevel === "amber"
        ? "#d9a93e"
        : "#8b5cf6";
  // 淡底（2026-11-16 用户反馈）：同色系 RGB 的低透明字面量——CSS 变量
  // 没法直接做 alpha 分解，三档各写两份（实心底 8% / track 22%）。底色
  // 跟随语义档变色，占用越高底色越「暖」，不引入第四种颜色语言。
  const rgb =
    warnLevel === "red" ? "239,68,68" : warnLevel === "amber" ? "217,169,62" : "139,92,246";
  const trackColor = `rgba(${rgb},0.22)`;
  // 压缩触发刻度：threshold 在环上对应的圆弧位置（12 点起顺时针）。阈值
  // ≥ 窗口时刻度退化为整圈，不画（异常配置，无参考意义）。
  const thresholdPctOnRing = hasThreshold ? Math.min(100, (ctx.threshold! / ctx.window) * 100) : 0;
  const showTick = hasThreshold && thresholdPctOnRing > 4 && thresholdPctOnRing < 96;
  const tickAngle = (thresholdPctOnRing / 100) * 2 * Math.PI - Math.PI / 2;
  const tickX1 = 10 + (R - 2.6) * Math.cos(tickAngle);
  const tickY1 = 10 + (R - 2.6) * Math.sin(tickAngle);
  const tickX2 = 10 + (R + 2.6) * Math.cos(tickAngle);
  const tickY2 = 10 + (R + 2.6) * Math.sin(tickAngle);
  const suggest = warnLevel !== "ok";
  const title = hasThreshold
    ? tr("topbar.contextTitleThreshold", {
        used: fmtTokens(ctx.tokens),
        window: fmtTokens(ctx.window),
        percent: ctx.percent.toFixed(0),
        threshold: fmtTokens(ctx.threshold!),
        compactPct: ctx.compact_pct!.toFixed(0),
      })
    : tr("topbar.contextTitle", {
        used: fmtTokens(ctx.tokens),
        window: fmtTokens(ctx.window),
        percent: ctx.percent.toFixed(0),
      });
  return (
    <span
      className="inline-flex items-center justify-center"
      title={title + (suggest ? " — " + tr("topbar.contextSuggestCompact") : "")}
    >
      <svg width="20" height="20" viewBox="0 0 20 20" aria-hidden>
        {/* 淡底：实心圆 8% 同色系——弧线浮在柔光底上（用户反馈 2026-11-16
            「最好能有个淡淡的底色」），track 同步从硬灰线换成 22% 同色。 */}
        <circle cx="10" cy="10" r={R} fill={`rgba(${rgb},0.08)`} />
        <circle cx="10" cy="10" r={R} fill="none" stroke={trackColor} strokeWidth="2.5" />
        <circle
          cx="10"
          cy="10"
          r={R}
          fill="none"
          stroke={color}
          strokeWidth="2.5"
          strokeLinecap="round"
          strokeDasharray={C}
          strokeDashoffset={C * (1 - pct / 100)}
          transform="rotate(-90 10 10)"
        />
        {showTick && (
          <line
            x1={tickX1}
            y1={tickY1}
            x2={tickX2}
            y2={tickY2}
            stroke="currentColor"
            strokeWidth="1"
            opacity="0.55"
          />
        )}
        <text
          x="10"
          y="10"
          textAnchor="middle"
          dominantBaseline="central"
          fontSize="7"
          fill="currentColor"
          className="text-muted"
        >
          {ctx.percent >= 100 ? "!" : Math.round(pct)}
        </text>
      </svg>
    </span>
  );
}

function ToolDefinitionStatus({ status }: { status: ToolDisclosureStatus }) {
  const tr = useTranslations("shell.contextActivity");
  const grouped = new Map<string, string[]>();
  for (const item of status.loaded) {
    if (!item || typeof item.name !== "string" || typeof item.source !== "string") continue;
    const names = grouped.get(item.source) ?? [];
    names.push(item.name);
    grouped.set(item.source, names);
  }
  return (
    <section aria-label={tr("toolDefinitions")} className="border-b border-line py-2.5" data-testid="tool-disclosure-status">
      <div aria-live="polite" aria-atomic="true">
        <h3 className="text-xs font-semibold">{tr("toolDefinitions")} · {tr(status.mode === "deferred" ? "toolDefinitionsDeferred" : "toolDefinitionsFull")}</h3>
        <p className="mt-0.5 text-xs text-muted">
          {tr(status.mode === "deferred" ? "toolDefinitionsCount" : "toolDefinitionsAttached", {
            count: status.bound, remaining: status.available - status.bound,
          })}
        </p>
      </div>
      {grouped.size > 0 && (
        <details className="mt-1 text-xs">
          <summary className="cursor-pointer rounded py-1 text-muted focus-visible:outline focus-visible:outline-violet">{tr("toolDefinitionsFound")}</summary>
          <ul className="space-y-1 border-l border-line pl-3">
            {[...grouped].map(([source, names]) => (
              <li key={source} className="break-words">
                <span>{source === "Built-in" ? tr("toolDefinitionsBuiltIn") : source}</span>
                <ul className="mt-0.5 text-muted">{names.map((name) => <li key={name}><code>{name}</code></li>)}</ul>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

export function ContextActivityButton({ sessionId, context }: { sessionId: string; context?: ContextState | null }) {
  const tr = useTranslations("shell");
  const locale = useLocale();
  const localTime = useMemo(() => new Intl.DateTimeFormat(locale, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  }), [locale]);
  const activity = useContextActivity(sessionId);
  const unread = activity.records.filter((item) => !activity.seen.includes(item.id)).length;
  const [snapshot, setSnapshot] = useState<ContextActivity[] | null>(null);
  const anchor = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const id = useId();
  const open = snapshot !== null;

  const close = useCallback((restore = false) => {
    setSnapshot(null);
    if (restore) anchor.current?.focus({ preventScroll: true });
  }, []);
  const hideOffscreen = useCallback(() => close(), [close]);
  function showLatest() {
    setSnapshot(activity.records);
    markContextActivityRead(sessionId, activity.records);
    if (list.current) list.current.scrollTop = 0;
    closeButton.current?.focus({ preventScroll: true });
  }
  useEffect(() => {
    if (snapshot?.length && !activity.records.length) close();
  }, [snapshot, activity.records, close]);
  useLayoutEffect(() => {
    if (open) closeButton.current?.focus({ preventScroll: true });
  }, [open]);
  useEffect(() => {
    if (!open) return;
    const outside = (event: Event) => {
      const target = event.target;
      if (target instanceof Node && !anchor.current?.contains(target) && !panel.current?.contains(target)) close();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      close(true);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open, close]);

  const label = tr("contextActivity.button", { count: unread });
  const occupancy = context?.window ? tr("contextActivity.percent", { percent: Math.round(context.percent) }) : tr("contextActivity.unknown");
  return (
    <>
      <button ref={anchor} type="button" data-testid="context-activity-button" aria-haspopup="dialog"
        aria-label={`${label} · ${occupancy}`} aria-expanded={open} aria-controls={open ? id : undefined}
        onClick={() => { if (open) close(true); else showLatest(); }}
        title={context?.window ? undefined : occupancy}
        className="ui-action-icon relative inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-card hover:text-txt aria-expanded:bg-card">
        {context?.window ? <OccupancyRing ctx={context} tr={tr} /> : (
          <span className="inline-flex size-5 items-center justify-center rounded-full border border-line2 text-[9px]" aria-hidden>—</span>
        )}
        {unread > 0 && <span data-testid="context-activity-unread" className="absolute right-1 top-1 size-1.5 rounded-full bg-violet" aria-hidden />}
      </button>
      {snapshot && (
        <FloatingPane id={id} anchor={anchor} panelRef={panel} prefer="below" bottomSheet width={375} height={448}
          role="dialog" aria-labelledby={`${id}-title`} onAnchorHidden={hideOffscreen}
          className="data-[placement=bottom]:rounded-b-none" data-testid="context-activity-panel">
          <header className="flex shrink-0 items-center justify-between border-b border-line px-3 py-2">
            <h2 id={`${id}-title`} className="text-sm font-semibold">{tr("contextActivity.title")}</h2>
            <button ref={closeButton} type="button" className="rounded p-1.5 text-muted hover:bg-card2 hover:text-txt"
              aria-label={tr("contextActivity.close")} onClick={() => close(true)}>
              <X className="size-4" aria-hidden />
            </button>
          </header>
          <div ref={list} className="min-h-0 overflow-auto overscroll-contain px-3" tabIndex={snapshot.length ? 0 : undefined}
            role="region" aria-label={tr("contextActivity.entries")}>
            {activity.toolDisclosure && <ToolDefinitionStatus status={activity.toolDisclosure} />}
            {snapshot.length ? (
              <ol className="divide-y divide-line">
                {[...snapshot].reverse().map((entry) => {
                  const count = entry.count ?? 0;
                  const [title, detail] = (() => {
                    switch (entry.kind) {
                      case "cleared": return [
                        tr("contextActivity.cleared"),
                        tr("contextActivity.clearedDetail", { count, freed: entry.freed ?? 0 }),
                      ];
                      case "compaction": return entry.outcome
                        ? [tr("contextActivity.manualCompaction"), entry.detail ?? ""]
                        : [tr("contextActivity.compaction"), tr("contextActivity.compactionDetail", { count })];
                      case "tool_cleanup": return [
                        tr("contextActivity.cleanup"),
                        tr(entry.historical ? "contextActivity.cleanupHistory" : "contextActivity.cleanupDetail", { count }),
                      ];
                      case "folder_rules": return [
                        tr("contextActivity.rules"),
                        entry.file ? tr("contextActivity.ruleFileDetail", { file: entry.file }) : tr("contextActivity.rulesDetail"),
                      ];
                      case "memory": return [tr("contextActivity.memory"), tr("contextActivity.memoryDetail")];
                      case "compaction_paused": return [tr("contextActivity.compactionPaused"),
                        tr(entry.reason === "ineffective" ? "contextActivity.compactionPausedIneffective"
                          : "contextActivity.compactionPausedFailed", { count })];
                      case "tool_disclosure": return [tr("contextActivity.toolDefinitionsChanged"),
                        tr(entry.mode === "deferred" ? "contextActivity.toolDefinitionsDeferred" : "contextActivity.toolDefinitionsFull")];
                      case "role_tools":
                      case "mcp_tools": return [
                        tr(entry.kind === "role_tools" ? "contextActivity.roleTools" : "contextActivity.mcpTools"),
                        tr("contextActivity.toolCountDetail", { previous: entry.previous_count ?? "—", count }),
                      ];
                    }
                  })();
                  const at = entry.at === undefined ? null : new Date(entry.at * 1000);
                  return (
                    <li key={entry.id} data-testid="context-activity-entry" data-compaction-outcome={entry.outcome} className="py-2.5">
                      <div className="flex flex-wrap items-baseline justify-between gap-x-2">
                        <h3 className="text-xs font-semibold">{title}</h3>
                        {at && <time className="text-[11px] text-muted" dateTime={at.toISOString()}>
                          {localTime.format(at)}
                        </time>}
                      </div>
                      {detail && <p className="mt-0.5 whitespace-pre-wrap break-words text-xs leading-relaxed text-muted">{detail}</p>}
                    </li>
                  );
                })}
              </ol>
            ) : !activity.toolDisclosure && <p className="py-5 text-xs text-muted">{tr("contextActivity.empty")}</p>}
          </div>
          {unread > 0 && (
            <div className="flex shrink-0 justify-end border-t border-line px-3 py-1">
              <button type="button" onClick={showLatest} className="rounded px-2 py-2 text-xs text-violet hover:bg-card2">
                {tr("contextActivity.viewNew", { count: unread })}
              </button>
            </div>
          )}
        </FloatingPane>
      )}
    </>
  );
}
