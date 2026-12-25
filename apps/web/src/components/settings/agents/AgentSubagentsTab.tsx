"use client";

// AgentSubagentsTab — 「子智能体」第七页签（agent-product-review v1.3 P14）。
//
// 每个父智能体独立的子类型模型表：按类型列出名称、职责、类型默认、当前覆盖、
// 预计生效来源与模型、工具范围。解析预览来自 GET /api/agents/{id}/subagent-models，
// 与派发共用服务端同一解析器（spawn.resolve_subagent_model）。
// 契约：
//  - 类型表加载失败 → 显示重试，绝不提交空映射（P14-04）；其它页签的保存不受影响；
//  - 绑定失效 → 行内显示原绑定、原因与实际回退来源（P14-03）；
//  - 保存仅作用于当前智能体后续创建的子任务；在途任务用启动时模型（scopeNote）；
//  - 未保存离开有提示（dirty 由 AgentDetail 统一处理）。

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { AgentSubagentModels, SubagentModelRow, SubagentTypeInfo } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import { decodeSubBinding, encodeSubBinding, type SubDraft } from "@/lib/agents/agentDirectory";

export type SubagentTabState = {
  /** null = 类型表未加载 / 加载失败（保存时省略 subagent_models）。 */
  types: string[] | null;
  draft: SubDraft;
};

export function SubagentsTab({
  agent,
  state,
  readOnly,
  onState,
  feedback, catalog,
}: {
  agent: AgentConfig;
  state: SubagentTabState;
  readOnly: boolean;
  onState: (next: SubagentTabState) => void;
  catalog?: SubagentTypeInfo[];
  feedback?: { text: string; ok: boolean } | null;
}) {
  const t = useTranslations("settings.agents");
  const td = useTranslations("settings.agents.dir.subagents");
  const tdAll = useTranslations("settings.agents.dir");
  const g = useGinno();
  const [preview, setPreview] = useState<AgentSubagentModels | null>(null);
  const [loadErr, setLoadErr] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);

  // 类型表 + 解析预览（无父会话上下文：跟随父会话只做提示）。
  useEffect(() => {
    let alive = true;
    setLoadErr(false);
    api
      .getAgentSubagentModels(agent.id)
      .then((r) => {
        if (!alive) return;
        setPreview(r);
      })
      .catch(() => {
        if (!alive) return;
        setLoadErr(true);
        // Failed previews must not erase unsaved model bindings.
      });
    return () => {
      alive = false;
    };
  }, [agent.id, agent.revision, reloadKey, catalog]);

  const enabledGroups = Object.entries(g.providers)
    .filter(([, p]) => p.enabled)
    .map(([pid, p]) => ({
      pid,
      name: p.name || pid,
      models: ((Array.isArray(p.models) && p.models.length ? p.models : [p.default_model || p.model || ""]) as string[]).filter(Boolean),
    }));
  const overridden = state.types === null ? Object.keys(agent.subagent_models ?? {}).length : Object.values(state.draft).filter((v) => v !== "").length;

  const setRow = (ty: string, v: string) => {
    if (!preview) return;
    const types = [...new Set([...preview.rows.map(row => row.type), ...Object.keys(agent.subagent_models ?? {})])];
    const saved = Object.fromEntries(types.map(key => [key, encodeSubBinding(agent.subagent_models?.[key])]));
    onState({ types, draft: { ...saved, ...state.draft, [ty]: v } });
  };
  const providerName = (pid: string) => g.providers[pid]?.name || pid;
  const sourceLabel = (r: SubagentModelRow) => {
    switch (r.effective.source) {
      case "override":
        return td("override");
      case "type":
        return td("inheritType");
      default:
        return td("inheritParent");
    }
  };

  // 首帧（挂载后、effect 置 loading 之前）preview 还是 null 且 loadErr 为 false：若按
  // loading 判断会先渲染一帧「加载失败」告警再换成骨架（P14-04 显示矩阵实测：告警节点
  // 挂载 1ms 后被卸载重建）。没有预览且没有出错 = 加载中，与 loading 标志无关。
  if (!preview && !loadErr) {
    return (
      <div className="flex flex-col gap-2" role="status" aria-live="polite">
        <div className="h-4 w-40 animate-pulse rounded bg-card2" />
        <div className="h-4 w-64 animate-pulse rounded bg-card2" />
        <div className="h-4 w-52 animate-pulse rounded bg-card2" />
      </div>
    );
  }
  if (loadErr || !preview) {
    return (
      <div className="rounded-lg border border-red/30 bg-red/5 px-4 py-3 text-sm text-txt" role="alert">
        <p>{td("loadFailed")}</p>
        <button
          type="button"
          onClick={() => setReloadKey((k) => k + 1)}
          className="mt-2 min-h-11 rounded-lg border border-line px-3 py-1.5 text-xs text-txt hover:border-violet/30"
        >
          {td("retry")}
        </button>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3" data-subagent-overridden={preview.overridden}>
      <p className="text-sm text-txt">{td("overridden", { n: overridden, total: preview.rows.length })}</p>
      {!preview.rows[0]?.has_parent && <p className="text-xs text-faint">{td("noParent")}</p>}
      {feedback && <p className={`text-xs ${feedback.ok ? "text-violet" : "text-red"}`}>{feedback.text}</p>}

      <ul className="flex flex-col gap-2">
        {preview.rows.map((r) => {
          const v = state.draft[r.type] ?? encodeSubBinding(agent.subagent_models?.[r.type]);
          const saved = !!agent.subagent_models?.[r.type];
          const rowError = feedback && !feedback.ok && feedback.text.includes(`subagent_models['${r.type}']`)
            ? feedback.text : null;
          const errorId = `subagent-binding-${r.type}-error`;
          const dirtyRow = v !== encodeSubBinding(agent.subagent_models?.[r.type]);
          return (
            <li key={r.type} className="rounded-lg border border-line px-3 py-2" data-subagent-type={r.type}>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span className="font-mono text-sm text-txt">{r.type}</span>
                <span className="min-w-0 flex-1 truncate text-[11px] text-faint" title={r.description}>
                  {r.description}
                </span>
                <span className="text-[11px] text-faint">
                  {td("toolScope")}: {r.tools_allow.length ? r.tools_allow.join(", ") : td("unlimited")}
                </span>
              </div>
              {rowError && (
                <p id={errorId} role="alert" className="mt-1 break-words text-xs text-red">
                  {rowError}
                </p>
              )}
              {r.invalid_reason && (
                <p className="mt-1 text-xs text-amber-700" role="status">
                  {td("invalidReason", { reason: r.invalid_reason, fallback: sourceLabel(r) })}
                </p>
              )}
              <div className="mt-2 grid items-center gap-2 grid-cols-[repeat(auto-fit,minmax(min(100%,165px),1fr))]">
                <label className="flex min-w-0 flex-col gap-1 text-xs text-muted">
                  <span>{r.type_model ? td("typeDefault", { model: r.type_model }) : td("noTypeDefault")}</span>
                  <select
                    aria-label={`${r.type} ${td("pick")}`}
                    aria-invalid={rowError ? true : undefined}
                    aria-describedby={rowError ? errorId : undefined}
                    disabled={readOnly}
                    value={v}
                    onChange={(e) => setRow(r.type, e.target.value)}
                    className="field min-h-[var(--ui-control-h)] min-w-0 text-sm"
                  >
                    <option value="">{saved ? td("resetInherit") : td("inheritParent")}</option>
                    {enabledGroups.map((grp) => (
                      <optgroup key={grp.pid} label={grp.name}>
                        {grp.models.map((m) => (
                          <option key={`${grp.pid}|${m}`} value={encodeSubBinding({ provider: grp.pid, model: m })}>
                            {m}
                          </option>
                        ))}
                        <option value={encodeSubBinding({ provider: grp.pid, model: "" })}>
                          {td("providerDefault")} · {grp.name}
                        </option>
                      </optgroup>
                    ))}
                    {(() => {
                      // 幽灵项：已保存但供应商现已停用 / 删除的绑定保持可见可改（P14-03）。
                      const b = decodeSubBinding(v);
                      return b && !enabledGroups.some((grp) => grp.pid === b.provider && (!b.model || grp.models.includes(b.model))) ? (
                        <option value={v}>
                          {providerName(b.provider)} · {b.model || td("providerDefault")}
                        </option>
                      ) : null;
                    })()}
                  </select>
                </label>
                <div className="flex flex-col text-xs text-muted sm:text-right">
                  <span className="text-[11px] text-faint">{td("source")}</span>
                  <span className="text-txt">{dirtyRow ? v ? td("override") : r.type_model ? td("inheritType") : td("inheritParent") : sourceLabel(r)}</span>
                </div>
                <div className="flex flex-col text-xs text-muted sm:text-right">
                  <span className="text-[11px] text-faint">{td("actualModel")}</span>
                  <span className="break-all text-txt" title={r.effective.model}>
                    {dirtyRow
                      ? v
                        ? (() => {
                            const b = decodeSubBinding(v);
                            return b ? `${providerName(b.provider)} · ${b.model || td("providerDefault")}` : td("inheritParent");
                          })()
                        : r.type_model || td("inheritParent")
                      : r.effective.model
                        ? `${providerName(r.effective.provider)} · ${r.effective.model}`
                        : td("inheritParent")}
                  </span>
                </div>
              </div>
            </li>
          );
        })}
      </ul>
      <p className="text-[11px] text-faint">{td("scopeNote")}</p>
      <p className="text-[11px] text-faint">{t("subModelsNote")}</p>
      {readOnly && <p className="text-xs text-muted">{tdAll("readOnly")}</p>}
    </div>
  );
}
