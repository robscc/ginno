"use client";
/**
 * 记忆状态卡（契约 §7 选择器）：实际采集模式 + 阻断、条目计数、不生效原因、上次提炼、空闲状态、Hindsight 边界。
 * 纯展示：全部数据来自 FactStatus，自己不发请求。
 */
import type { FactStatus } from "@/lib/api/memoryP1";
import {
  blockerLabel, captureModeLabel, factKindLabel, formatEpoch, hindsightStateLabel, idleBlockedLabel, ineffectiveReasonLabel, isAutoTrigger,
  minutesUntil, reasonRows, triggerLabel, type Lang,
} from "@/lib/memoryP1Panel";
import { fmt, p1t } from "./strings";

export const card = "rounded-xl border border-line bg-card p-4";
export const label = "text-xs text-muted";
export const btn = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2 disabled:opacity-50";

export function StatusCard({ status, lang, now }: { status: FactStatus; lang: Lang; now: number }) {
  const t = p1t(lang);
  const policy = status.policy;
  const blocker = policy.blocker;
  const explicit = policy.capture_mode !== "off" && policy.policy.capture === "review";
  const modeLabel = explicit ? t.explicit : captureModeLabel(policy.capture_mode, lang);
  const hints = { review: t.captureReviewHint, "auto-save": t.captureAutoHint, off: t.captureOffHint };
  const reason = explicit ? t.explicitHint : hints[policy.capture_mode];
  const reasons = reasonRows(status.reasons).filter((r) => r.count > 0);
  const idle = status.idle;
  // 区分后台自动（空闲 / 归档触发的提炼）与手动提炼（聊天记住、历史提炼、手动池提炼）
  const lastOrigin = isAutoTrigger(status.last_distill_trigger) ? t.originAuto : status.last_distill_trigger ? t.originManual : "";
  const idleIn = minutesUntil(idle.due_at, now);
  return (
    <div className={card} data-testid="mem-p1-status">
      <h3 className="font-semibold text-txt">{t.statusTitle}</h3>

      {/* 实际采集模式：策略 × 全局开关推导后的真实行为，和模式差异的解释 */}
      <div className="mt-2 flex flex-wrap items-center gap-2 text-sm text-txt">
        <span className={label}>{t.captureMode}</span>
        <span data-testid="mem-capture-mode" data-mode={policy.capture_mode}
          className={`rounded px-2 py-0.5 text-xs ${policy.capture_mode === "off" ? "text-red-600 night:text-red-400" : policy.capture_mode === "review" ? "bg-card2 text-txt" : "bg-card2 text-txt"}`}>
          {modeLabel}
        </span>
      </div>
      <p className={`${label} mt-1`} data-testid="mem-capture-reason">{reason}</p>
      {blocker && (
        <p role="status" data-testid="mem-capture-blocker" data-blocker={blocker} className="mt-1 text-xs text-amber-700 night:text-amber-400">
          {`${t.captureBlocker}${t.separator}${blockerLabel(blocker, lang)}`}
          {blocker === "global_capture_off" && <span className="ml-1">· {t.globalSwitchHint}</span>}
        </p>
      )}
      <p className={`${label} mt-1`} data-testid="mem-p1-policy-line">
        {`${t.policyLine}：${policy.policy.capture} → ${policy.policy.write_target} · ${t.poolLine}：${!explicit && policy.capture_mode !== "off" && policy.auto_distill_pool ? "✓" : "✗"} (${policy.pool_threshold})`}
      </p>

      {/* Hindsight 边界：auto_write 恒 false（契约钉住） */}
      <p className={`${label} mt-1`} data-testid="mem-p1-hindsight" data-state={status.hindsight.state}>
        {`${t.hindsightLine}：${hindsightStateLabel(status.hindsight.state, lang)}${status.hindsight.bank ? ` (${status.hindsight.bank})` : ""} · ${t.hindsightNote}`}
      </p>

      {/* 计数 */}
      <dl className="mt-3 grid grid-cols-2 gap-2 text-sm text-txt sm:grid-cols-3" data-testid="mem-fact-counts"
        data-effective={status.counts.effective} data-pending={status.counts.pending_proposals}
        data-conflict={status.counts.conflict} data-archived={status.counts.archived} data-pool={status.counts.pool_entries}>
        <dt className={label}>{t.effective}</dt><dd data-testid="mem-count-effective">{status.counts.effective}</dd>
        <dt className={label}>{t.pending}</dt><dd data-testid="mem-count-pending">{status.counts.pending_proposals}</dd>
        <dt className={label}>{t.conflict}</dt><dd data-testid="mem-count-conflict">{status.counts.conflict}</dd>
        <dt className={label}>{t.archived}</dt><dd data-testid="mem-count-archived">{status.counts.archived}</dd>
        <dt className={label}>{t.pool}</dt><dd data-testid="mem-count-pool">{status.counts.pool_entries}</dd>
        <dt className={label}>{t.pkind}</dt>
        <dd data-testid="mem-count-by-kind" className="text-xs">
          {(Object.keys(status.counts.by_kind) as (keyof typeof status.counts.by_kind)[])
            .map((k) => `${factKindLabel(k, lang)} ${status.counts.by_kind[k]}`).join(" · ")}
        </dd>
      </dl>

      {/* 不生效原因：整体原因与逐条原因合并计数，0 的不列 */}
      <h4 className={`${label} mt-3`}>{t.reasonsTitle}</h4>
      {reasons.length === 0 ? (
        <p className="text-xs text-txt" data-testid="mem-ineffective-none">{t.allEffective}</p>
      ) : (
        <ul className="mt-1 text-xs text-txt" data-testid="mem-ineffective-reasons">
          {reasons.map((r) => (
            <li key={r.reason} data-reason={r.reason} data-count={r.count}>
              <span data-testid="mem-ineffective-label">{ineffectiveReasonLabel(r.reason, lang)}</span>
              <span className="mx-1 font-mono text-muted">{r.reason}</span> × {r.count}
            </li>
          ))}
        </ul>
      )}

      {/* 上次提炼 */}
      <p className={`${label} mt-3`} data-testid="mem-last-distill" data-trigger={status.last_distill_trigger ?? undefined}>
        {`${t.lastDistill}：${status.last_distilled_at
          ? `${formatEpoch(status.last_distilled_at, lang)} · ${t.trigger} ${triggerLabel(status.last_distill_trigger, lang)}${lastOrigin ? `（${lastOrigin}）` : ""}`
          : t.neverDistilled}`}
      </p>

      {/* 空闲自动提炼 */}
      <div className="mt-2 text-xs text-txt" data-testid="mem-p1-idle-state" data-blocked={idle.blocked} data-due={idle.due}>
        <span className="font-semibold">{`${t.idleTitle}：`}</span>
        <span data-testid="mem-p1-idle-explain">{idleBlockedLabel(idle.blocked, lang)}</span>
        <span className={`${label} ml-2`}>
          {`${t.idleLastActivity}：${idle.last_activity_at ? formatEpoch(idle.last_activity_at, lang) : t.idleNoActivity}`}
          {idle.enabled && !idle.due && idleIn !== null ? ` · ${fmt(t.idleIn, { minutes: idleIn })}` : ""}
          {idle.due ? ` · ${t.idleDueNow}` : ""}
        </span>
      </div>
    </div>
  );
}
