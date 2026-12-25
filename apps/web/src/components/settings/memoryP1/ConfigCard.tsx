"use client";
/**
 * 自动策略卡：空闲自动提炼开关 + 分钟数（5..1440）、条目自动归档天数（0 = 关）、自动提炼类别。
 * 本地校验不通过 → 保存禁用；保存带 If-Match 版本；冲突保留本地草稿。
 */
import { useEffect, useState } from "react";
import { FACT_KINDS, type FactKind, type MemoryP1Config } from "@/lib/api/memoryP1";
import { factKindLabel, parseArchiveDays, parseIdleMinutes, type Lang } from "@/lib/memoryP1Panel";
import { p1t } from "./strings";
import { btn, card, label } from "./StatusCard";

export interface ConfigCardProps {
  config: MemoryP1Config;
  saved?: number;
  onDirty?: (value:boolean) => void;
  lang: Lang;
  busy: boolean;
  conflict: boolean;
  onSave: (patch: Partial<MemoryP1Config>, version: number) => void;
}

const input = "w-full rounded border border-line2 bg-card2 px-2 py-1 text-sm text-txt disabled:opacity-50";

export function ConfigCard({ config: latest, lang, busy, conflict, onSave, saved, onDirty }: ConfigCardProps) {
  const t = p1t(lang);
  const [config, setConfig] = useState(latest);
  const [idleEnabled, setIdleEnabled] = useState(config.idle_distill);
  const [minutes, setMinutes] = useState(String(config.idle_minutes));
  const [days, setDays] = useState(String(config.archive_after_days));
  const [archiveDistill, setArchiveDistill] = useState(config.archive_distill);
  const [kinds, setKinds] = useState<FactKind[]>(config.auto_kinds);
  useEffect(() => { setIdleEnabled(config.idle_distill); setMinutes(String(config.idle_minutes)); setDays(String(config.archive_after_days)); setKinds(config.auto_kinds); setArchiveDistill(config.archive_distill); }, [config]);

  const minutesVal = parseIdleMinutes(minutes);
  const daysVal = parseArchiveDays(days);
  const dirty = idleEnabled !== config.idle_distill || archiveDistill !== config.archive_distill || minutesVal !== config.idle_minutes || daysVal !== config.archive_after_days
    || kinds.length !== config.auto_kinds.length || kinds.some((k) => !config.auto_kinds.includes(k));
  useEffect(() => {onDirty?.(dirty);}, [dirty,onDirty]);
  useEffect(() => {
    if (!dirty || (saved === latest.version && latest.version !== config.version)) setConfig(latest);
  }, [dirty, latest, saved, config.version]);
  const outdated = latest.version !== config.version;
  const invalid = minutesVal === null || daysVal === null || (idleEnabled && kinds.length === 0);
  return (
    <div className={card} data-testid="mem-p1-config">
      <h3 className="font-semibold text-txt">{t.configTitle} <span className={label}>v{config.version}</span></h3>
      <div className="mt-2 flex flex-col gap-2 text-sm text-txt">
        <label className="flex items-center gap-2">
          <input type="checkbox" data-testid="mem-p1-idle-enabled" className="h-4 w-4 accent-violet-600" checked={idleEnabled} disabled={busy}
            onChange={(e) => setIdleEnabled(e.target.checked)} />{t.idleEnabled}
        </label>
        <label className="flex flex-col gap-1">
          <span>{t.idleMinutes}</span>
          <input data-testid="mem-p1-idle-minutes" aria-label={t.idleMinutes} className={input} inputMode="numeric" value={minutes} disabled={busy || !idleEnabled}
            aria-invalid={minutesVal === null} onChange={(e) => setMinutes(e.target.value)} />
          {minutesVal === null && <span role="alert" className="text-xs text-red-600 night:text-red-400" data-testid="mem-p1-idle-minutes-invalid">{t.invalidMinutes}</span>}
        </label>
        <label className="flex flex-col gap-1">
          <span>{t.archiveDays}</span>
          <input data-testid="mem-p1-archive-days" aria-label={t.archiveDays} className={input} inputMode="numeric" value={days} disabled={busy}
            aria-invalid={daysVal === null} onChange={(e) => setDays(e.target.value)} />
          {daysVal === null && <span role="alert" className="text-xs text-red-600 night:text-red-400" data-testid="mem-p1-archive-days-invalid">{t.invalidDays}</span>}
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" data-testid="mem-p1-archive-distill" className="h-4 w-4 accent-violet-600" checked={archiveDistill} disabled={busy}
            onChange={(e) => setArchiveDistill(e.target.checked)} />{t.archiveDistill}
        </label>
        <p className={`${label} pl-6`} data-testid="mem-p1-archive-distill-hint">{t.archiveDistillHint}</p>
        <fieldset className="flex flex-col gap-1" data-testid="mem-p1-auto-kinds">
          <legend className="text-xs text-muted">{t.autoKinds}</legend>
          {FACT_KINDS.map((k) => (
            <label key={k} className="flex items-center gap-2">
              <input type="checkbox" data-testid="mem-p1-kind" data-kind={k} className="h-4 w-4 accent-violet-600" checked={kinds.includes(k)} disabled={busy}
                onChange={(e) => setKinds(e.target.checked ? [...kinds, k] : kinds.filter((x) => x !== k))} />{factKindLabel(k, lang)}
            </label>
          ))}
        </fieldset>
      </div>
      <button type="button" data-testid="mem-p1-config-save" className={`${btn} mt-3`} disabled={busy || !dirty || invalid || outdated}
        onClick={() => { onSave({ idle_distill: idleEnabled, idle_minutes: minutesVal ?? config.idle_minutes, archive_after_days: daysVal ?? 0, archive_distill: archiveDistill, auto_kinds: kinds }, config.version); }}>
        {t.saveConfig}
      </button>
      {dirty && <button type="button" className={btn} disabled={busy} onClick={() => setConfig({...latest})}>{lang === "zh" ? "放弃修改" : "Discard edits"}</button>}
      {(conflict || outdated) && <span role="alert" className="ml-2 text-xs text-amber-700 night:text-amber-400" data-testid="mem-p1-config-conflict">{t.configConflict}</span>}
    </div>
  );
}
