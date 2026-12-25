"use client";
/**
 * 全自动记忆卡（2026-12-19）：一个开关 + 真实模式 + 生效限制。
 * 开关复用策略双字段 capture=auto-save × write_target=agent；翻转即保存（父组件发一次 PUT），
 * 没有本地草稿态、没有「保存」按钮——开关显示的就是服务端已保存的值。
 * 纯展示 + 一个回调；保存 / 刷新 / 失败提示都在 MemoryP1Panel。
 * 可访问性：role=switch + aria-checked；原生 button 可键盘操作；颜色只用主题 token（暗色自动适配）；
 * 窄屏下标题与开关各占一行（flex-wrap）。
 */
import type { FactStatus } from "@/lib/api/memoryP1";
import { autoEffective, type Lang } from "@/lib/memoryP1Panel";
import { fmt, p1t } from "./strings";
import { card, label } from "./StatusCard";

export interface AutoMemoryCardProps {
  status: FactStatus;
  lang: Lang;
  busy: boolean;
  onToggle: (on: boolean) => void;
}

export function AutoMemoryCard({ status, lang, busy, onToggle }: AutoMemoryCardProps) {
  const t = p1t(lang);
  const policy = status.policy.policy;
  const on = policy.capture === "auto-save" && policy.write_target === "agent";
  const eff = autoEffective(status, lang);
  const switchId = "mem-auto-switch";
  return (
    <div className={card} data-testid="mem-auto-card" data-on={on} data-mode={eff.mode} data-blocker={eff.blocker}>
      <div className="flex flex-wrap items-start gap-3">
        <div className="min-w-0 flex-1 basis-60">
          <h3 className="font-semibold text-txt">{t.autoTitle}</h3>
          <label htmlFor={switchId} className="mt-1 block text-sm text-txt">{t.autoOn}</label>
        </div>
        <button type="button" id={switchId} role="switch" data-testid="mem-auto-switch" aria-checked={on} aria-label={t.autoOn}
          className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border border-line2 transition-colors disabled:opacity-50 ${on ? "bg-violet-600" : "bg-card2"}`}
          disabled={busy} onClick={() => onToggle(!on)}>
          <span aria-hidden data-testid="mem-auto-switch-knob"
            className={`inline-block h-4 w-4 rounded-full bg-white shadow transition-transform ${on ? "translate-x-5" : "-translate-x-0.5 ml-0.5"}`} />
        </button>
      </div>

      {/* 开关说明 + 一键启用：关闭时按钮与开关做同一件事（同一个 PUT），给不习惯开关的人一个明确的入口 */}
      <p className={`${label} mt-2`} data-testid="mem-auto-hint">{on ? t.autoHintOn : t.autoHintOff}</p>
      {!on && (
        <button type="button" data-testid="mem-auto-enable" className="mt-2 rounded-md border border-line2 px-3 py-1 text-xs text-txt hover:bg-card2 disabled:opacity-50"
          disabled={busy} onClick={() => onToggle(true)}>{t.autoEnableNow}</button>
      )}

      {/* 真实模式：开了但被全局开关 / 归档压低时如实说明 */}
      <p className="mt-2 text-xs text-txt" data-testid="mem-auto-effective" data-mismatch={eff.mismatch}>
        <span className="font-semibold">{`${t.autoRealMode}：`}</span>
        <span data-testid="mem-auto-effective-mode">{eff.modeText}</span>
        {eff.mismatch && on && (
          <span role="status" data-testid="mem-auto-blocked" className="ml-2 text-amber-700 night:text-amber-400">
            {`${t.captureBlocker}${t.separator}${eff.blockerText || t.autoHintOff}`}
          </span>
        )}
      </p>

      <h4 className={`${label} mt-3`}>{t.autoLimitsTitle}</h4>
      <ul className="mt-1 list-disc space-y-1 pl-5 text-xs text-txt" data-testid="mem-auto-limits">
        <li data-testid="mem-auto-limit-personal">{t.limitPersonal}</li>
        <li data-testid="mem-auto-limit-global">{t.limitGlobal}</li>
        <li data-testid="mem-auto-limit-pool">{fmt(t.limitPool, { n: status.policy.pool_threshold })}</li>
        <li data-testid="mem-auto-limit-hindsight">{t.limitHindsight}</li>
      </ul>
      <p className={`${label} mt-2`} data-testid="mem-auto-manual-note">{t.manualDistillNote}</p>
    </div>
  );
}
