"use client";

// AgentIdentityTab — 「身份与模型」页签（P04-01）。
// 头像（图标 / 颜色）、名称、职责、系统提示词、供应商、模型、思考档位。
// 跟随全局默认与手动绑定用文字区分；失效模型保留原值并标注（幽灵项）。
// 受控草稿：值在 AgentDetail 里持有，未保存改动由那里统一做「保存 / 放弃 / 取消」。

import { useId, useRef, useState } from "react";
import { Maximize2, SlidersHorizontal, UserRound, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import type { AgentConfig } from "@/lib/types";
import type { IdentityDraft } from "@/lib/agents/agentDirectory";

export function AgentIdentityTab({
  agent,
  draft,
  readOnly,
  onChange,
}: {
  agent: AgentConfig;
  draft: IdentityDraft;
  readOnly: boolean;
  onChange: (patch: Partial<IdentityDraft>) => void;
}) {
  const t = useTranslations("settings.agents");
  const td = useTranslations("settings.agents.dir");
  const g = useGinno();
  const uid = useId();
  const providerName = (pid?: string | null) => (pid && g.providers[pid]?.name) || pid || "";
  const modelList: string[] = (() => {
    const p = g.providers[draft.provider || g.defaultProvider || ""];
    if (!p) return [];
    return (Array.isArray(p.models) && p.models.length ? p.models : [p.default_model || p.model || ""]).filter(
      (m): m is string => !!m,
    );
  })();
  const modelGhost = draft.model && !modelList.includes(draft.model) ? draft.model : "";
  const ts = useTranslations("settings.agents.studio");
  const editor = useRef<HTMLDialogElement>(null);
  function applyExpanded() {
    onChange({ system_prompt: expanded });
    editor.current?.close();
  }
  const [expanded, setExpanded] = useState("");
  const prompt = {
    value: draft.system_prompt,
    spellCheck: false,
    onChange: (e: React.ChangeEvent<HTMLTextAreaElement>) => onChange({ system_prompt: e.target.value }),
  };
  const count = ts("count", { count: Array.from(draft.system_prompt).length });

  return (
    <fieldset disabled={readOnly} className="flex min-w-0 flex-col gap-4 pb-2">
      <legend className="sr-only">{td("tabs.identity")}</legend>
      <section className="space-y-2">
        <div className="flex items-center justify-between gap-2 text-sm font-semibold text-txt">
          <h3 className="flex items-center gap-2"><UserRound size={15} className="text-faint" />{ts("profile")}</h3>
        </div>
        <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,185px),1fr))] gap-3">
          <div>
            <label htmlFor={`${uid}-name`} className="field-label">{t("nameLabel")}</label>
            <input id={`${uid}-name`} required className="field" value={draft.name} onChange={(e) => onChange({ name: e.target.value })} />
          </div>
          <div>
            <label htmlFor={`${uid}-desc`} className="field-label">{td("identity.descriptionLabel")}</label>
            <input id={`${uid}-desc`} className="field" placeholder={td("identity.descriptionPlaceholder")}
              value={draft.description} onChange={(e) => onChange({ description: e.target.value })} />
          </div>
        </div>
      </section>
      <section>
        <div className="mb-2 flex flex-wrap items-center gap-3">
          <label htmlFor={`${uid}-prompt`} className="text-sm font-semibold text-txt">{t("systemPromptLabel")}</label>
          <span className="ml-auto text-xs tabular-nums text-faint">{count}</span>
          <button type="button" className="flex items-center gap-1 text-xs text-violet" onClick={() => { setExpanded(draft.system_prompt); editor.current?.showModal(); }}>
            <Maximize2 size={13} />{ts("expand")}
          </button>
        </div>
        <textarea id={`${uid}-prompt`} className="field min-h-[clamp(160px,27vh,360px)] resize-y !p-3 !text-[13px] !leading-6" {...prompt} />
        <p className="mt-1 text-xs text-faint">{ts("promptHint")}</p>
        <dialog onKeyDown={e => {
          if (e.key === "Escape") e.stopPropagation();
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); applyExpanded(); }
        }} ref={editor} aria-label={t("systemPromptLabel")} className="m-auto w-[min(900px,92vw)] rounded-2xl border border-line bg-card p-0 text-txt shadow-xl backdrop:bg-black/40">
          <div className="flex h-[80vh] flex-col gap-3 p-5">
            <div className="flex items-center gap-3">
              <h3 className="truncate font-semibold">{draft.name} · {t("systemPromptLabel")}</h3>
              <button type="button" className="ml-auto text-muted" aria-label={ts("cancel")} onClick={() => editor.current?.close()}><X size={18} /></button>
            </div>
            <textarea aria-label={t("systemPromptLabel")} className="field min-h-0 flex-1 resize-none !p-4 !text-sm !leading-7" spellCheck={false} value={expanded} onChange={e => setExpanded(e.target.value)} />
            <div className="flex items-center gap-3 text-xs text-muted">{ts("count", { count: Array.from(expanded).length })}
              <button type="button" className="ml-auto" onClick={() => editor.current?.close()}>{ts("cancel")}</button>
              <button type="button" className="rounded-lg bg-violet px-4 py-2 text-white" onClick={applyExpanded}>{ts("done")}</button>
            </div>
          </div>
        </dialog>
      </section>
      <section className="border-t border-line pt-3">
        <h3 className="mb-2 flex items-center gap-2 text-sm font-semibold text-txt"><SlidersHorizontal size={15} className="text-faint" />{ts("models")}<button type="button" className="ml-auto text-xs font-normal text-violet" onClick={() => onChange({ provider: "", model: "", thinking_effort: "" })}>{ts("follow")}</button></h3>
        <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,150px),1fr))] gap-2">
        <div>
          <label htmlFor={`${uid}-provider`} className="field-label">{t("providerLabel")}</label>
          <select id={`${uid}-provider`} className="field" value={draft.provider} onChange={(e) => onChange({ provider: e.target.value, model: "" })}>
            <option value="">{t("followDefault", { provider: providerName(g.defaultProvider) || g.defaultProvider || "custom" })}</option>
            {draft.provider && !(draft.provider in g.providers) && <option value={draft.provider}>{draft.provider}</option>}
            {Object.entries(g.providers).map(([id, p]) => (
              <option key={id} value={id}>
                {p.name || id}
                {p.enabled ? "" : t("disabledSuffix")}
              </option>
            ))}
          </select>
          {!draft.provider && agent.provider === "custom" && !agent.provider_explicit && <p className="text-xs text-faint">{t("modelFollowDefault")}</p>}
        </div>
        <div>
          <label htmlFor={`${uid}-model`} className="field-label">{t("modelLabel")}</label>
          <select id={`${uid}-model`} className="field" value={draft.model} onChange={(e) => onChange({ model: e.target.value })}>
            <option value="">{t("providerDefaultModel")}</option>
            {modelGhost && <option value={modelGhost}>{modelGhost} · {t("modelNotInList")}</option>}
            {modelList.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
          {draft.provider && !g.providers[draft.provider]?.enabled && draft.provider in g.providers && (
            <div className="mt-0.5 text-[11px] text-amber-700">
              {t("providerWarn", { provider: draft.provider, default: g.defaultProvider || "custom" })}
            </div>
          )}
        </div>
        <div>
          <label htmlFor={`${uid}-effort`} className="field-label">{t("thinkingEffortLabel")}</label>
          <select id={`${uid}-effort`} className="field" value={draft.thinking_effort} onChange={(e) => onChange({ thinking_effort: e.target.value })}>
            <option value="">{t("thinkingEffortAuto")}</option>
            <option value="off">{t("thinkingEffortOff")}</option>
            <option value="low">{t("thinkingEffortLow")}</option>
            <option value="medium">{t("thinkingEffortMedium")}</option>
            <option value="high">{t("thinkingEffortHigh")}</option>
          </select>
        </div>
        </div>
        <p className="mt-2 text-xs text-faint">{ts("modelHint")}</p>
      </section>
    </fieldset>
  );
}
