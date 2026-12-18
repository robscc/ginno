"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { OwnerGuard } from "@/lib/ownerGuard";
import type { AgentConfig } from "@/lib/types";
import { ConfirmModal } from "../ConfirmModal";

/**
 * 旧库待认领区（P12-07，验收 P12-07）。与下方「生效区」物理分开：
 * 这里的条目属于升级前的全局库，没有所有者、零注入；认领后才进入某个
 * 智能体的 pending（仍不注入），在那个人的生效区审核采纳后才注入。
 *
 * 纪律：
 * - 每条都可见正文（按条预览）+ 归属可信度；unknown/mixed 明确标注「无/存疑」；
 * - 一次认领只指定**一个**目标（页面顶部的目标下拉，默认当前管理对象）；
 *   trusted 条目只能选证据指向的那个人（目标不符则该行不可勾选）；
 * - 认领请求打到目标人的 `/legacy/claim`（服务端强制只写目标人）；
 * - 切换管理对象时迟到的预览回包一律丢弃（OwnerGuard）。
 */
export function LegacyClaimsSection({
  agentId,
  onChanged,
}: {
  agentId: string;
  /** 认领落盘后通知宿主刷新生效区（认领来的规则会出现在目标人的待确认里）。 */
  onChanged?: () => void;
}) {
  const t = useTranslations("instincts");
  const [data, setData] = useState<api.LegacyOverview | null>(null);
  const [agents, setAgents] = useState<AgentConfig[]>([]);
  const [target, setTarget] = useState(agentId);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const guard = useRef(new OwnerGuard()).current;
  if (guard.current !== agentId) guard.bind(agentId);

  const load = useCallback(async () => {
    const live = guard.scope();
    try {
      const [overview, list] = await Promise.all([
        api.getLegacyRules(agentId),
        agents.length ? Promise.resolve(agents) : api.listAgents().catch(() => [] as AgentConfig[]),
      ]);
      if (!live()) return;
      setData(overview);
      if (list.length) setAgents(list);
    } catch {
      if (live()) setMsg(t("legacy.loadFail"));
    }
    // agents 只在首次拉取，之后作为已加载的缓存使用
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId, t, agents.length]);

  useEffect(() => {
    void 0; // 快照只用于说明「本 effect 绑定的是哪个对象」
    setData(null);
    setSelected(new Set());
    setMsg("");
    setTarget(agentId);
    void load();
    return () => guard.bind("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId]);

  const pending = (data?.rules ?? []).filter((r) => !r.claim || r.claim.state !== "done");
  const claimed = (data?.rules ?? []).filter((r) => r.claim && r.claim.state === "done");
  const inv = data?.inventory;
  if (!inv || !(inv.rules ?? 0) && !pending.length && !claimed.length) return null;

  const claimable = (r: api.LegacyRule) =>
    r.parseable && (!r.claim || r.claim.state !== "done")
    && (r.trust !== "trusted" || r.suggested_agent_id === target);

  const toggle = (ref: string) => {
    setSelected((cur) => {
      const next = new Set(cur);
      if (next.has(ref)) next.delete(ref);
      else next.add(ref);
      return next;
    });
  };

  const runClaim = async () => {
    const refs = [...selected];
    const live = guard.scope();
    setConfirming(false);
    setBusy(true);
    setMsg("");
    try {
      const r = await api.claimLegacyRules(target, refs);
      if (!live()) return;
      setSelected(new Set());
      setMsg(t("legacy.claimDone", { n: r.claimed ?? 0, a: r.already ?? 0, id: target }));
      await load();
      onChanged?.();
    } catch {
      if (live()) setMsg(t("legacy.claimFail"));
    } finally {
      if (live()) setBusy(false);
    }
  };

  return (
    <section
      className="mb-4 rounded-lg border border-amber/40 bg-amber/5 px-3 py-2.5"
      data-testid="instincts-legacy"
      aria-label={t("legacy.title")}
    >
      <h2 className="mb-1 flex flex-wrap items-center gap-2 text-xs font-semibold text-amber">
        <span>{t("legacy.titleCount", { n: pending.length })}</span>
        {inv?.frozen ? (
          <span className="rounded bg-line px-1 py-px text-[10px] font-normal text-faint">{t("legacy.frozen")}</span>
        ) : (
          <span className="rounded bg-line px-1 py-px text-[10px] font-normal text-faint">{t("legacy.inPlace")}</span>
        )}
      </h2>
      <p className="mb-2 text-[11px] leading-snug text-muted" data-testid="instincts-legacy-note">
        {t("legacy.notice", { n: inv?.rules ?? 0, o: inv?.observations ?? 0 })}
      </p>
      {pending.length > 0 && (
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
          <label className="flex items-center gap-1 text-muted">
            <span>{t("legacy.target")}</span>
            <select
              aria-label={t("legacy.target")}
              data-testid="instincts-legacy-target"
              value={target}
              disabled={busy}
              onChange={(e) => {
                setTarget(e.target.value);
                setSelected(new Set());
              }}
              className="rounded-md border border-line bg-card2 px-2 py-1 text-xs"
            >
              {agents
                .filter((a) => a.id && !a.archived_at)
                .map((a) => (
                  <option key={a.id} value={a.id}>{a.name || a.id} ({a.id})</option>
                ))}
            </select>
          </label>
          <button
            type="button"
            disabled={busy || selected.size === 0 || !target}
            onClick={() => setConfirming(true)}
            data-testid="instincts-legacy-claim"
            className="rounded-md bg-amber/20 px-2 py-1 text-amber hover:bg-amber/30 disabled:opacity-50"
          >
            {t("legacy.claimSelected", { n: selected.size })}
          </button>
        </div>
      )}
      <div className="space-y-2" data-testid="instincts-legacy-pending">
        {pending.map((r) => {
          const ok = claimable(r);
          return (
            <div
              key={r.ref}
              data-testid="instincts-legacy-row"
              data-trust={r.trust}
              className="rounded-md border border-line bg-card px-2.5 py-2 text-xs"
            >
              <div className="flex items-start gap-2">
                <input
                  type="checkbox"
                  className="mt-0.5 h-4 w-4 shrink-0 accent-amber"
                  aria-label={t("legacy.selectRow")}
                  disabled={!ok || busy}
                  checked={selected.has(r.ref)}
                  onChange={() => toggle(r.ref)}
                />
                <div className="min-w-0 flex-1">
                  <div className="truncate">
                    <span className="text-muted">{t("field.trigger")}{t("legacy.colon")}</span>{r.trigger || r.id}
                  </div>
                  <div className="truncate">
                    <span className="text-muted">{t("field.behavior")}{t("legacy.colon")}</span>{r.behavior}
                  </div>
                  <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-faint">
                    <span>{t(`legacy.trust.${r.trust}`)}</span>
                    {r.trust === "trusted" && (
                      <span className="text-amber" data-testid="instincts-legacy-suggested">
                        {t("legacy.suggested", { id: r.suggested_agent_id })}
                      </span>
                    )}
                    <span>{r.scope === "global" ? t("scope.global") : r.project_slug}</span>
                    <span>{t("field.confidence")} {r.confidence == null ? "—" : r.confidence.toFixed(1)}</span>
                    <span>{t("legacy.evidenceCount", { n: r.evidence_count })}</span>
                    {r.parseable === false && <span className="text-red">{t("legacy.unparseable")}</span>}
                    {r.parseable && !ok && r.trust !== "trusted" && r.claim?.state === "pending" && (
                      <span className="text-red">{t("legacy.claimInterrupted")}</span>
                    )}
                  </div>
                </div>
              </div>
            </div>
          );
        })}
      </div>
      {claimed.length > 0 && (
        <details className="mt-2 text-[11px] text-muted" data-testid="instincts-legacy-claimed">
          <summary className="cursor-pointer">{t("legacy.claimedTitle", { n: claimed.length })}</summary>
          <ul className="mt-1 space-y-0.5">
            {claimed.map((r) => (
              <li key={r.ref} className="truncate">
                {t("legacy.claimedLine", { t: r.trigger || r.id, a: r.claim?.agent_id ?? "", i: r.claim?.instinct_id ?? "" })}
              </li>
            ))}
          </ul>
        </details>
      )}
      {msg && <div role="status" className="mt-2 text-[11px] text-muted">{msg}</div>}
      {confirming && (
        <ConfirmModal
          title={t("legacy.confirmTitle")}
          message={t("legacy.confirm", { n: selected.size, id: target })}
          confirmLabel={t("legacy.confirmOk")}
          onConfirm={() => void runClaim()}
          onCancel={() => setConfirming(false)}
        />
      )}
    </section>
  );
}
