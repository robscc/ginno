"use client";

// SubagentTypesEditor — 全局子智能体类型编辑区（原 AgentsSettings 2026-10-12 区块
// 抽出；P14-06：保存 = 独立动作，先展示影响范围并确认后写一次，取消零写入）。
// 类型的 tools_allow 是 spawn 时套在子代身上的工具收紧层（subagent P3 contract 1）：
// 空清单 = 不收紧（子代继承全量并集工具集，含 MCP）。类型只能进一步缩小权限。

import { useEffect, useState } from "react";
import { langOf, memoryCatalog } from "@/lib/memoryP1Panel";
import { useLocale, useTranslations } from "next-intl";
import { ChevronUp } from "lucide-react";
import * as api from "@/lib/runtime";
import type { SubagentTypeInfo, SubagentTypeImpact } from "@/lib/runtime";
import { ConfirmModal } from "@/components/ConfirmModal";

const TOOL_SUGGESTIONS = ["*", "mcp_*", "todo_*", "read_*", "write_*", "grep_*", "bash"];

type Feedback = { text: string; ok: boolean };

export function SubagentTypesEditor({
  subTypes,
  onUpdated, onDirtyChange,
}: {
  onDirtyChange?: (dirty: boolean) => void;
  subTypes: SubagentTypeInfo[];
  onUpdated: (t: SubagentTypeInfo) => void;
}) {
  const t = useTranslations("settings.agents");
  const messages = memoryCatalog[langOf(useLocale())].subagentTypes;
  type TypeDraft = { revision?: string; description: string; tools: string[]; model: string; body: string };
  const [drafts, setDrafts] = useState<Record<string, TypeDraft>>({});
  const [input, setInput] = useState<Record<string, string>>({});
  const [bodyOpen, setBodyOpen] = useState<Record<string, boolean>>({});
  // 卡片化（2026-10-14）：类型卡默认收起为摘要，点开进编辑体。
  const [tyOpen, setTyOpen] = useState<Record<string, boolean>>({});
  const [msg, setMsg] = useState<Record<string, Feedback>>({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});

  const draftOf = (ty: SubagentTypeInfo): TypeDraft =>
    drafts[ty.name] ?? {
      revision: ty.revision,
      description: ty.description,
      tools: [...(ty.tools_allow ?? [])],
      model: ty.model,
      body: ty.body ?? "",
    };
  const dirty = subTypes.some(ty => {
    const d = drafts[ty.name];
    return input[ty.name]?.trim() || (d && (d.description !== ty.description || d.body !== (ty.body ?? "") ||
      d.model !== ty.model || JSON.stringify(d.tools) !== JSON.stringify(ty.tools_allow ?? [])));
  });
  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);
  const patch = (ty: SubagentTypeInfo, p: Partial<TypeDraft>) => {
    setDrafts((d) => ({ ...d, [ty.name]: { ...(d[ty.name] ?? draftOf(ty)), ...p } }));
    setMsg((m) => (m[ty.name] ? { ...m, [ty.name]: undefined as never } : m));
  };
  const addPattern = (ty: SubagentTypeInfo) => {
    const d = draftOf(ty);
    const raw = (input[ty.name] || "").trim();
    setInput((m) => ({ ...m, [ty.name]: "" }));
    if (!raw) return;
    const next = [...d.tools];
    for (const p of raw.split(",").map((s) => s.trim()).filter(Boolean)) {
      if (!next.includes(p)) next.push(p);
    }
    patch(ty, { tools: next });
  };
  // P14-06：全局类型编辑是独立动作——保存前先取影响范围（继承者 / 显式覆盖者），
  // 明确确认后才写一次；取消 → 全局写入 0 次。
  const [pending, setPending] = useState<{ ty: SubagentTypeInfo; impact: SubagentTypeImpact } | null>(null);
  const [impactBusy, setImpactBusy] = useState<string | null>(null);

  async function save(ty: SubagentTypeInfo) {
    setImpactBusy(ty.name);
    try {
      const impact = await api.getSubagentTypeImpact(ty.name);
      setPending({ ty, impact });
    } catch {
      // 影响范围取不到时不静默放行：按 0/0 展示并要求确认。
      setPending({ ty, impact: { type: ty.name, inheriting: [], overriding: [], tools_allow: [] } });
    } finally {
      setImpactBusy(null);
    }
  }
  async function doSave() {
    const ty = pending?.ty;
    if (!ty) return;
    setPending(null);
    const d = draftOf(ty);
    setBusy((b) => ({ ...b, [ty.name]: true }));
    setMsg((m) => ({ ...m, [ty.name]: undefined as never }));
    try {
      const r = await api.updateSubagentType(ty.name, {
        expected_revision: d.revision,
        description: d.description,
        tools_allow: d.tools,
        model: d.model,
        body: d.body,
      });
      if (r.ok && r.type) {
        setDrafts((prev) => {
          const next = { ...prev };
          delete next[ty.name];
          return next;
        });
        onUpdated(r.type);
        setMsg((m) => ({ ...m, [ty.name]: { text: t("saved"), ok: true } }));
      } else {
        const text = r.code === "SUBAGENT_TYPE_REVISION_CONFLICT"
          ? messages.revisionConflict
          : r.error || t("saveFailed");
        setMsg((m) => ({ ...m, [ty.name]: { text, ok: false } }));
      }
    } catch {
      setMsg((m) => ({ ...m, [ty.name]: { text: t("connError"), ok: false } }));
    } finally {
      setBusy((b) => ({ ...b, [ty.name]: false }));
    }
  }

  const td = useTranslations("settings.agents.dir.subagents");
  const confirm = pending ? (
    <ConfirmModal
      title={td("impactTitle", { type: pending.ty.name })}
      message={`${td("impactBody", { a: pending.impact.inheriting.length, b: pending.impact.overriding.length })}
${pending.impact.inheriting.map((x) => x.name).join("、") || "—"}`}
      confirmLabel={td("confirmGlobal")}
      onConfirm={() => void doSave()}
      onCancel={() => setPending(null)}
    />
  ) : null;

  if (subTypes.length === 0) {
    return (
      <div className="mt-2">
        {confirm}
        <label className="field-label">{t("subTypesLabel")}</label>
        <div className="mt-1 text-[11px] text-faint">{t("subTypesEmpty")}</div>
      </div>
    );
  }
  return (
    <div className="mt-2">
      {confirm}
      <label className="field-label">{t("subTypesLabel")}</label>
      <div className="mt-0.5 text-[11px] text-faint">{t("subTypesNote")}</div>
      <div
        className="mt-2 grid gap-2"
        style={{ gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 340px), 1fr))" }}
      >
        {subTypes.map((ty) => {
          const d = draftOf(ty);
          const open = !!tyOpen[ty.name];
          const locked = busy[ty.name] || impactBusy === ty.name || pending?.ty.name === ty.name;
          return (
            <div
              key={ty.name}
              onClick={() => !open && setTyOpen((m) => ({ ...m, [ty.name]: true }))}
              className={`rounded-lg border bg-card ${
                open
                  ? "col-span-full border-violet/40 p-3"
                  : "cursor-pointer border-line px-2.5 py-1.5 hover:border-violet/30"
              }`}
            >
              <div className="flex min-w-0 items-center gap-2">
                <span className="shrink-0 font-mono text-body text-txt">{ty.name}</span>
                {d.tools.length === 0 ? (
                  <span className="shrink-0 rounded-full border border-green/40 bg-green/10 px-1.5 text-label leading-4 text-green">
                    {t("emptyAllowsAll")}
                  </span>
                ) : (
                  <span className="shrink-0 text-label text-faint">{t("toolsCount", { n: d.tools.length })}</span>
                )}
                {!open && (
                  <span className="min-w-0 flex-1 truncate text-meta text-faint" title={d.description}>
                    {d.description}
                  </span>
                )}
                <div className="ml-auto flex shrink-0 items-center gap-1">
                  {msg[ty.name] && (
                    <span role="status" className={`text-meta ${msg[ty.name]!.ok ? "text-violet" : "text-red"}`}>
                      {msg[ty.name]!.text}
                    </span>
                  )}
                  {open && (
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        setTyOpen((m) => ({ ...m, [ty.name]: false }));
                      }}
                      className="ui-action-icon text-faint hover:text-violet"
                      title={t("collapseCard")}
                    >
                      <ChevronUp className="h-3.5 w-3.5" />
                    </button>
                  )}
                  <button
                    onClick={() => void save(ty)}
                    disabled={busy[ty.name] || impactBusy !== null || pending !== null}
                    aria-label={`${td("globalEdit")} ${ty.name}`}
                    className="ui-action shrink-0 whitespace-nowrap rounded-md border border-violet/40 px-2 text-meta text-violet hover:bg-violet/10 disabled:opacity-50"
                  >
                    {busy[ty.name] ? t("saving") : td("globalEdit")}
                  </button>
                </div>
              </div>
              <div
                className={`grid transition-[grid-template-rows,opacity] duration-300 ease-out ${
                  open ? "grid-rows-[1fr] opacity-100" : "pointer-events-none grid-rows-[0fr] opacity-0"
                }`}
              >
                <fieldset disabled={locked} className="min-w-0 overflow-hidden">
              <label className="field-label mt-2">{t("typeDescLabel")}</label>
              <input
                className="field text-sm"
                value={d.description}
                onChange={(e) => patch(ty, { description: e.target.value })}
              />
              <label className="field-label mt-2">{t("toolsAllowLabel")}</label>
              <div className="mt-1 flex flex-wrap items-center gap-1.5 rounded-md border border-line2 bg-base/60 px-2 py-1.5">
                {d.tools.map((tool) => (
                  <span
                    key={tool}
                    className="flex items-center gap-1 rounded-full border border-line2 bg-card2/60 px-2 py-px font-mono text-[11px] text-muted"
                  >
                    {tool}
                    <button
                      onClick={() => patch(ty, { tools: d.tools.filter((x) => x !== tool) })}
                      className="opacity-60 hover:opacity-100"
                      title={t("removeTitle")}
                    >
                      ×
                    </button>
                  </span>
                ))}
                <input
                  className="min-w-[7rem] flex-1 bg-transparent text-xs text-txt outline-none placeholder:text-faint"
                  placeholder={d.tools.length ? t("addPatternPlaceholder") : t("emptyAllowsAll")}
                  list={`type-tools-${ty.name}`}
                  value={input[ty.name] || ""}
                  onChange={(e) => {
                    const value = e.target.value;
                    if (!drafts[ty.name]) patch(ty, {});
                    setInput((m) => ({ ...m, [ty.name]: value }));
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === ",") {
                      e.preventDefault();
                      addPattern(ty);
                    } else if (e.key === "Backspace" && !input[ty.name]) {
                      patch(ty, { tools: d.tools.slice(0, -1) });
                    }
                  }}
                  onBlur={() => addPattern(ty)}
                />
                <datalist id={`type-tools-${ty.name}`}>
                  {TOOL_SUGGESTIONS.map((s) => (
                    <option key={s} value={s} />
                  ))}
                </datalist>
              </div>
              <div className="mt-0.5 text-[11px] text-faint">{t("globsNote")}</div>
              <div className="mt-2 grid grid-cols-[7rem_1fr] items-center gap-2">
                <label className="field-label">{t("typeModelLabel")}</label>
                <div>
                  <input
                    className="field text-sm"
                    placeholder={t("typeModelNote")}
                    value={d.model}
                    onChange={(e) => patch(ty, { model: e.target.value })}
                  />
                </div>
              </div>
              <button
                onClick={() => setBodyOpen((m) => ({ ...m, [ty.name]: !m[ty.name] }))}
                className="mt-2 text-[11px] text-faint transition-colors hover:text-muted"
              >
                {bodyOpen[ty.name] ? "▾" : "▸"} {t("typeBodyLabel")}
              </button>
              {bodyOpen[ty.name] && (
                <textarea
                  className="field mt-1 min-h-40 font-mono text-xs leading-relaxed"
                  value={d.body}
                  onChange={(e) => patch(ty, { body: e.target.value })}
                  spellCheck={false}
                />
              )}
                </fieldset>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
