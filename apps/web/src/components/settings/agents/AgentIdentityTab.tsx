"use client";

// AgentIdentityTab — 「身份与模型」页签（P04-01）。
// 头像（图标 / 颜色）、名称、职责、系统提示词、供应商、模型、思考档位。
// 跟随全局默认与手动绑定用文字区分；失效模型保留原值并标注（幽灵项）。
// 受控草稿：值在 AgentDetail 里持有，未保存改动由那里统一做「保存 / 放弃 / 取消」。

import { useId } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import { AGENT_HEX, agentHex } from "@/lib/theme";
import { AgentIcon } from "@/components/icons";
import type { AgentConfig } from "@/lib/types";
import type { IdentityDraft } from "@/lib/agents/agentDirectory";

const ICONS = [
  "terminal", "search", "pen-line", "message-square", "book", "star",
  "zap", "boxes", "workflow", "list", "clock", "eye", "duck",
];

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
  const cur = { ...draft, icon: draft.icon || agent.icon, color: draft.color || agent.color };
  const modelList: string[] = (() => {
    const p = g.providers[cur.provider];
    if (!p) return [];
    return (Array.isArray(p.models) && p.models.length ? p.models : [p.default_model || p.model || ""]).filter(
      (m): m is string => !!m,
    );
  })();
  const modelGhost = cur.model && !modelList.includes(cur.model) ? cur.model : "";
  const iconOptions = cur.icon && !ICONS.includes(cur.icon) ? [cur.icon, ...ICONS] : ICONS;
  const hex = agentHex(cur.color);

  return (
    <fieldset disabled={readOnly} className="flex flex-col gap-3">
      {readOnly && <p className="text-xs text-muted">{td("readOnly")}</p>}
      <legend className="sr-only">{td("tabs.identity")}</legend>

      <div className="flex items-start gap-3">
        <span
          aria-hidden
          className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl"
          style={{ background: hex + "22", color: hex }}
        >
          <AgentIcon name={cur.icon} className="h-6 w-6" />
        </span>
        <div className="grid flex-1 gap-2 sm:grid-cols-[1fr_10rem_10rem]">
          <div>
            <label htmlFor={`${uid}-name`} className="field-label">{t("nameLabel")}</label>
            <input id={`${uid}-name`} className="field" value={draft.name} onChange={(e) => onChange({ name: e.target.value })} />
          </div>
          <div>
            <label htmlFor={`${uid}-icon`} className="field-label">{t("iconLabel")}</label>
            <select id={`${uid}-icon`} className="field" value={cur.icon} onChange={(e) => onChange({ icon: e.target.value })}>
              {iconOptions.map((i) => (
                <option key={i} value={i}>{i}</option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor={`${uid}-color`} className="field-label">{t("colorLabel")}</label>
            <select id={`${uid}-color`} className="field" value={cur.color} onChange={(e) => onChange({ color: e.target.value })}>
              {cur.color && !(cur.color in AGENT_HEX) && <option value={cur.color}>{cur.color}</option>}
              {Object.entries(AGENT_HEX).map(([k, v]) => (
                <option key={k} value={k}>{k}</option>
              ))}
            </select>
          </div>
        </div>
      </div>

      <div>
        <label htmlFor={`${uid}-desc`} className="field-label">{td("identity.descriptionLabel")}</label>
        <input
          id={`${uid}-desc`}
          className="field"
          placeholder={td("identity.descriptionPlaceholder")}
          value={draft.description}
          onChange={(e) => onChange({ description: e.target.value })}
        />
      </div>

      <div>
        <label htmlFor={`${uid}-prompt`} className="field-label">{t("systemPromptLabel")}</label>
        <textarea
          id={`${uid}-prompt`}
          className="field min-h-40 font-mono text-xs leading-relaxed"
          rows={6}
          value={draft.system_prompt}
          onChange={(e) => onChange({ system_prompt: e.target.value })}
        />
        <div className="mt-0.5 text-[11px] text-faint">{t("takeEffectNote")}</div>
      </div>

      <div className="grid gap-2 sm:grid-cols-3">
        <div>
          <label htmlFor={`${uid}-provider`} className="field-label">{t("providerLabel")}</label>
          <select id={`${uid}-provider`} className="field" value={draft.provider} onChange={(e) => onChange({ provider: e.target.value })}>
            <option value="">{t("followDefault", { provider: providerName(g.defaultProvider) || g.defaultProvider || "custom" })}</option>
            {draft.provider && !(draft.provider in g.providers) && <option value={draft.provider}>{draft.provider}</option>}
            {Object.entries(g.providers).map(([id, p]) => (
              <option key={id} value={id}>
                {p.name || id}
                {p.enabled ? "" : t("disabledSuffix")}
              </option>
            ))}
          </select>
          <div className="mt-0.5 text-[11px] text-faint">
            {cur.provider === "custom" && !agent.provider_explicit ? t("modelFollowDefault") : t("applyNote")}
          </div>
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
          <div className="mt-0.5 text-[11px] text-faint">{t("thinkingEffortNote")}</div>
        </div>
      </div>
    </fieldset>
  );
}
