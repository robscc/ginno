"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { OwnerGuard } from "@/lib/ownerGuard";
import { ConfirmModal } from "../ConfirmModal";

/**
 * 演化技能草稿区（P12-06）：evolve 产物是**本人专属技能草稿**，审核前不可激活
 * （草稿目录不在任何技能加载层上）。这里列出草稿/已通过/已驳回三种状态并
 * 提供审核：通过 = 安装到 agents/<id>/skills/<name>/SKILL.md（仅本人可见，
 * 不写公共库）；驳回 = 不安装。切换管理对象时迟到的回包一律丢弃。
 */
export function SkillDraftsSection({ agentId }: { agentId: string }) {
  const t = useTranslations("instincts");
  const [drafts, setDrafts] = useState<api.SkillDraft[]>([]);
  const [approving, setApproving] = useState<api.SkillDraft | null>(null);
  const [msg, setMsg] = useState("");
  const guard = useRef(new OwnerGuard()).current;
  if (guard.current !== agentId) guard.bind(agentId);

  const load = useCallback(async () => {
    const live = guard.scope();
    try {
      const list = await api.listSkillDrafts(agentId);
      if (live()) setDrafts(list);
    } catch {
      if (live()) setMsg(t("drafts.loadFail"));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId, t]);

  useEffect(() => {
    setDrafts([]);
    setMsg("");
    setApproving(null);
    void load();
    return () => guard.bind("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId]);

  const review = async (d: api.SkillDraft, approve: boolean) => {
    const live = guard.scope();
    setApproving(null);
    setMsg("");
    try {
      const r = await api.reviewSkillDraft(agentId, d.name, approve);
      if (!live()) return;
      setMsg(approve ? t("drafts.approved", { s: d.name }) : t("drafts.rejected", { s: d.name }));
      await load();
    } catch {
      if (live()) setMsg(t("drafts.fail"));
    }
  };

  if (drafts.length === 0) return null;
  return (
    <section
      className="mb-4 rounded-lg border border-violet/30 bg-violet/5 px-3 py-2.5"
      data-testid="instincts-skill-drafts"
      aria-label={t("drafts.title")}
    >
      <h2 className="mb-2 text-xs font-semibold text-violet">{t("drafts.title")}</h2>
      <ul className="space-y-1.5">
        {drafts.map((d) => (
          <li
            key={d.name}
            data-testid="instincts-skill-draft"
            data-state={d.state}
            className="flex flex-wrap items-center justify-between gap-2 text-xs"
          >
            <span className="flex min-w-0 items-center gap-2">
              <span
                className={`rounded px-1 py-px text-[10px] ${
                  d.state === "approved"
                    ? "bg-green/10 text-green"
                    : d.state === "rejected"
                      ? "bg-line text-faint"
                      : "bg-amber/15 text-amber"
                }`}
              >
                {t(`drafts.state.${d.state}`)}
              </span>
              <span className="truncate font-mono">{d.name}</span>
              <span className="text-[10px] text-faint">
                {t("drafts.sources", { n: d.source_ids.length })}
                {d.installed ? ` · ${t("drafts.privateBadge")}` : ""}
              </span>
            </span>
            {d.state !== "approved" && (
              <span className="flex shrink-0 gap-1">
                <button
                  type="button"
                  data-testid="instincts-skill-approve"
                  className="rounded border border-green/40 px-1.5 py-0.5 text-green hover:bg-green/10"
                  onClick={() => setApproving(d)}
                >
                  {t("drafts.approve")}
                </button>
                <button
                  type="button"
                  data-testid="instincts-skill-reject"
                  className="rounded border border-line px-1.5 py-0.5 text-faint hover:bg-card2"
                  onClick={() => void review(d, false)}
                >
                  {t("drafts.reject")}
                </button>
              </span>
            )}
          </li>
        ))}
      </ul>
      <p className="mt-1 text-[10px] text-faint">{t("drafts.hint")}</p>
      {msg && <div role="status" className="mt-1 text-[11px] text-muted">{msg}</div>}
      {approving && (
        <ConfirmModal
          title={t("drafts.confirmTitle")}
          message={t("drafts.confirm", { s: approving.name, id: agentId })}
          confirmLabel={t("drafts.confirmOk")}
          onConfirm={() => void review(approving, true)}
          onCancel={() => setApproving(null)}
        />
      )}
    </section>
  );
}
