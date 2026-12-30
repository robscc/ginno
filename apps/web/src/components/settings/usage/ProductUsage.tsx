"use client";

import { useEffect, useRef, useState } from "react";
import { useMessages, useTranslations } from "next-intl";
import { getProductUsage, type ProductDays, type ProductUsageReport } from "@/lib/api/misc";
import { exact } from "./charts";
import { average, rankedSources, trend, type Metric, type SortKey } from "./productStats";
import styles from "./ProductUsage.module.css";

const metrics = ["turns", "sessions", "requests"] as const;
type Props = { report: ProductUsageReport };

export function ProductUsage() {
  const t = useTranslations("settings.productUsage");
  const nav = useTranslations("settings.nav.items");
  const [days, setDays] = useState<ProductDays>(30);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<ProductUsageReport | "error" | null>(null);
  const [metric, setMetric] = useState<Metric>("turns");
  const [sort, setSort] = useState<SortKey>("active_days");
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let current = true;
    getProductUsage(days).then(report => {
      if (current) setResult(report?.days === days ? report : "error");
    }).catch(() => {
      if (current) setResult("error");
    });
    return () => { current = false; };
  }, [days, attempt]);

  const report = result && result !== "error" && result.days === days ? result : null;
  return (
    <article className={`${styles.page} text-body text-txt tabular-nums`} data-product-usage>
      <header className={styles.row}>
        <div>
          <h2 className="text-page font-semibold">{nav("productUsage")}</h2>
          {report && <p className="text-muted">{t("range", { from: report.from_date, to: report.to_date })}</p>}
        </div>
        <div role="group" aria-label={t("period")} className="flex flex-wrap gap-1 rounded-lg border border-line p-1">
          {([7, 14, 30] as const).map(n => (
            <button key={n} aria-pressed={days === n} className="rounded-md px-2 hover:bg-base aria-pressed:bg-accent/15 aria-pressed:font-semibold"
              onClick={() => { if (n !== days) { setResult(null); setDays(n); } }}>
              {t("last", { days: n })}
            </button>
          ))}
        </div>
      </header>
      {!result && <p role="status">{t("loading")}</p>}
      {result === "error" && <div role="alert">{t("error")} <button className="underline" onClick={() => {
        setResult(null);
        setAttempt(n => n + 1);
      }}>{t("retry")}</button></div>}
      {report && <>
        <Totals report={report} />
        <section>
          <div className={styles.row}>
            <h3 className="text-title font-semibold">{t("trend")}</h3>
            <select aria-label={t("metric")} value={metric} onChange={e => setMetric(e.target.value as Metric)}>
              {metrics.map(key => <option key={key} value={key}>{t(key)}</option>)}
            </select>
          </div>
          {report.totals.requests && report.daily.length ? <Bars key={metric} report={report} metric={metric} />
            : <p className="mt-4 text-muted">{t("emptyChat")}</p>}
        </section>
        <section>
          <div className={styles.row}>
            <div><h3 className="text-title font-semibold">{t("distribution")}</h3><p className="text-muted">{t("hint")}</p></div>
            <select aria-label={t("sort")} value={sort} onChange={e => setSort(e.target.value as SortKey)}>
              <option value="active_days">{t("byDays")}</option>
              <option value="requests">{t("byRequests")}</option>
            </select>
          </div>
          <Sources report={report} sort={sort} expanded={expanded} toggle={() => setExpanded(!expanded)} />
        </section>
      </>}
      <details className="text-muted">
        <summary className="cursor-pointer text-txt underline">{t("privacy")}</summary>
        <p className="mt-2">{t("rules")}</p><p className="mt-2">{t("scope")}</p>
      </details>
    </article>
  );
}

function Totals({ report: { totals, days } }: Props) {
  const t = useTranslations("settings.productUsage");
  const items = [
    [t("active"), totals.active_days, t("activeHint")],
    [t("sessions"), totals.sessions, t("unique")],
    [t("turns"), totals.turns, t("turnAvg", { value: average(totals.turns, totals.active_days) })],
    [t("requests"), totals.requests, t("requestAvg", { value: average(totals.requests, totals.turns) })],
  ] as const;
  return <dl className={styles.stats}>
    {items.map(([label, value, hint], i) => <div key={label} className="bg-card p-3">
      <dt>{label}</dt>
      <dd className="my-1 text-2xl font-semibold">{exact(value)}
        {!i && <span className="text-body font-normal text-muted"> / {t("days", { count: days })}</span>}
      </dd>
      <dd className="text-meta text-muted">{hint}</dd>
    </div>)}
  </dl>;
}

function Bars({ report: { daily }, metric }: Props & { metric: Metric }) {
  const t = useTranslations("settings.productUsage");
  const { peak, index, ceiling } = trend(daily, metric);
  const [selected, pick] = useState(index);
  const day = daily[selected];
  const plot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = plot.current;
    if (el) el.scrollLeft = (index + 0.5) * el.scrollWidth / daily.length - el.clientWidth / 2;
  }, [index, daily.length]);
  return <>
    <div className={styles.chart}>
      <div className="flex flex-col justify-between text-right text-meta text-muted" aria-hidden>
        {[4, 3, 2, 1, 0].map(i => <span key={i}>{exact(i * ceiling / 4)}</span>)}
      </div>
      <div ref={plot} className={styles.plot} role="group" aria-label={t("trend")}>
        {daily.map((d, i) => <button key={d.date} aria-pressed={selected === i}
          tabIndex={selected === i ? 0 : -1}
          aria-label={`${d.date} ${t(metric)} ${exact(d[metric])}`}
          onMouseEnter={() => pick(i)} onFocus={() => pick(i)} onClick={() => pick(i)}
          onKeyDown={e => {
            const next = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: daily.length - 1 }[e.key];
            if (next === undefined) return;
            e.preventDefault();
            plot.current?.querySelectorAll("button")[next]?.focus();
          }}>
          <i style={{ height: `${100 * d[metric] / ceiling}%` }} />
          {(i === daily.length - 1 || (i % (daily.length === 30 ? 6 : daily.length === 14 ? 3 : 2) === 0 && i < daily.length - 2)) &&
            <span className="text-meta text-muted">{d.date.slice(5).replace("-", "/")}</span>}
        </button>)}
      </div>
    </div>
    <div aria-live="polite" className="flex flex-wrap gap-x-4 gap-y-1 rounded-lg bg-base p-3">
      <strong>{day.date}{peak > 0 && day[metric] === peak && ` · ${t("peak")}`}</strong>
      {metrics.map(key => <span key={key}>{t(key)} {exact(day[key])}</span>)}
    </div>
  </>;
}

function Sources({ report, sort, expanded, toggle }: Props & { sort: SortKey; expanded: boolean; toggle: () => void }) {
  const t = useTranslations("settings.productUsage");
  const names: Record<string, string> = useMessages().settings.productUsage.names;
  const rows = rankedSources(report, sort);
  if (!rows.length) return <p className="mt-4 text-muted">{t("emptySources")}</p>;
  return <>
    <table className={styles.table} aria-label={t("distribution")}>
      <thead className="text-muted"><tr>
        <th>{t("source")}</th><th>{sort === "requests" ? t("relative") : t("ratio", { days: report.days })}</th>
        <th>{t("activeDays")}</th><th>{t("volume")}</th>
      </tr></thead>
      <tbody>{(expanded ? rows : rows.slice(0, 5)).map(row => <tr key={row.source}>
        <th scope="row">{Object.prototype.hasOwnProperty.call(names, row.source) ? names[row.source] : row.source}</th>
        <td><div className="rounded bg-base"><div className="h-2 rounded bg-teal-700 night:bg-teal-400" style={{ width: `${row.percent}%` }} /></div></td>
        <td>{t("days", { count: row.active_days })}</td><td>{exact(row.requests)}</td>
      </tr>)}</tbody>
    </table>
    {rows.length > 5 && <button className="mt-2 underline" aria-expanded={expanded} onClick={toggle}>
      {expanded ? t("less") : t("more", { count: rows.length })}
    </button>}
  </>;
}
