"use client";

// 智能体目录的对话框：新建（空白 / 模板）、复制、归档、版本冲突（P04-01/03/05/06）。
// 统一用仓库的模态惯例：role=dialog + aria-modal、初始焦点在安全动作、Esc 关闭、
// 关闭后焦点回触发项（ConfirmModal 已实现；自定义弹窗沿用 useEscClose + autoFocus）。

import { useEffect, useId, useRef, useState } from "react";
import { IconDesigner } from "./IconDesigner";
import { AgentIcon } from "@/components/icons";
import { agentHex } from "@/lib/theme";
import { useLocale, useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { AgentApiError, AgentImpact } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import { useEscClose } from "@/components/team/useEscClose";
import { agentIdError, cloneRequestBody, draftPermissions, groupBlocks, revisionDiff } from "@/lib/agents/agentDirectory";

type Feedback = { text: string; ok: boolean };

function Shell({
  title,
  onClose,
  children,
  wide,
}: {
  title: string;
  onClose: () => void;
  children: React.ReactNode;
  wide?: boolean;
}) {
  useEscClose(onClose);
  const ref = useRef<HTMLDivElement>(null);
  // 关闭后焦点回到触发它的控件（P04-06 / P10-01）：挂载时记下 activeElement，
  // 卸载时若它仍在文档里就 focus 回去。
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    ref.current?.focus();
    return () => {
      if (prev && prev.isConnected) prev.focus();
    };
  }, []);
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onMouseDown={onClose}
    >
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        tabIndex={-1}
        // overflow-y-auto：内容超高时弹窗自身滚动，底部按钮始终可达（P10-01 窄屏 / 200% 缩放）。
      className={`flex max-h-[86vh] w-full flex-col overflow-y-auto rounded-xl border border-line bg-card p-4 shadow-2xl outline-none ${wide ? "max-w-xl" : "max-w-md"}`}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="text-sm font-semibold text-txt">{title}</div>
        {children}
      </div>
    </div>
  );
}

const Check = ({ label, k, v, set }: { label: string; k: string; v: boolean; set: (v: boolean) => void }) => (
  <label className="flex min-h-[var(--ui-control-h)] cursor-pointer items-center gap-2 text-[var(--ui-font)] text-txt">
    <input type="checkbox" className="h-4 w-4" checked={v} onChange={(e) => set(e.target.checked)} data-clone-opt={k} />
    {label}
  </label>
);

// ---------------- 新建（空白 / 模板 / 描述生成）----------------

export const AGENT_TEMPLATE_KEYS = ["general", "analyst", "writer"] as const;
export const AGENT_TEMPLATES: Record<string, { zh: { description: string; system_prompt: string }; en: { description: string; system_prompt: string } }> = {
  general: {
    zh: { description: "通用事务助手", system_prompt: "你是通用助手：准确理解任务，先给结论再给依据，必要时用工具核实。" },
    en: { description: "General assistant", system_prompt: "You are a general assistant: understand the task, answer conclusion-first with evidence, and verify with tools when needed." },
  },
  analyst: {
    zh: { description: "数据与文档分析", system_prompt: "你是分析助手：先读材料再下结论，区分事实与推断，给出可核对的依据。" },
    en: { description: "Data and document analysis", system_prompt: "You are an analyst: read the material first, separate facts from inferences, and give checkable evidence." },
  },
  writer: {
    zh: { description: "撰写与润色文稿", system_prompt: "你是写作助手：结构清晰、语气得体，按读者需要调整篇幅。" },
    en: { description: "Drafting and polishing", system_prompt: "You are a writer: clear structure, appropriate tone, length adapted to the reader." },
  },
};

export type NewAgentMode = "blank" | "template" | "describe";

export interface NewAgentDialogProps {
  onClose: () => void;
  onCreated: (a: AgentConfig) => void;
  /** 团队流程复用：标题 / 说明 / 提交按钮文案覆盖（设置页用默认值）。 */
  labels?: { title?: string; hint?: React.ReactNode; submit?: string; submitting?: string };
  /** 团队流程复用：在基础字段下方追加表单字段（模型 / 颜色）。 */
  extraFields?: React.ReactNode;
  /** 团队流程复用：把追加字段的值并入创建请求体。 */
  buildBody?: (base: Partial<AgentConfig>) => Partial<AgentConfig>;
  /** 创建前的额外确认（团队：创建后是否加入团队需另确认，不在此自动做）。 */
  beforeSubmit?: (body: Partial<AgentConfig>) => Promise<boolean>;
}

export function NewAgentDialog({ onClose, onCreated, labels, extraFields, buildBody, beforeSubmit }: NewAgentDialogProps) {
  const t = useTranslations("settings.agents.dir.create");
  const tu = useTranslations("ui");
  const [mode, setMode] = useState<NewAgentMode>("blank");
  const [template, setTemplate] = useState("general");
  const [name, setName] = useState("");
  const [id, setId] = useState("");
  const [duties, setDuties] = useState("");
  const [prompt, setPrompt] = useState("");
  const [icon, setIcon] = useState("");
  const [color, setColor] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Feedback | null>(null);
  // 描述生成（P04-04）：描述 → 草稿预览。预览 ≠ 已创建：取消后目录无占位。
  const [job, setJob] = useState("");
  const [draft, setDraft] = useState<api.AgentDraft | null>(null);
  const [granted, setGranted] = useState<Record<string, boolean>>({});
  const [genBusy, setGenBusy] = useState(false);
  const [genMsg, setGenMsg] = useState<Feedback | null>(null);
  // 模板内容按当前界面语言填充（可编辑）；只是起点，不是自动创建。
  const locale = useLocale();
  const idErr = id.trim() ? agentIdError(id) : null;
  const uid = useId();
  const cancelLabel = tu("common.cancel");
  const submitLabel = labels?.submit ?? t("create");
  const submittingLabel = labels?.submitting ?? t("creating");

  const pickTemplate = (k: string) => {
    setTemplate(k);
    const tpl = AGENT_TEMPLATES[k]?.[locale === "zh-CN" ? "zh" : "en"];
    if (tpl) {
      setDuties(tpl.description);
      setPrompt(tpl.system_prompt);
    }
  };

  const generate = async () => {
    if (genBusy || !job.trim()) return;
    setGenBusy(true);
    setGenMsg(null);
    try {
      const r = await api.generateAgentDraft(job.trim());
      if (r.ok && r.draft) {
        // 草稿只是填进表单的起点：用户改过的名称 / ID 不被覆盖。
        const d = r.draft;
        setDraft(d);
        if (!name.trim()) setName(d.name);
        setDuties(d.description);
        setPrompt(d.system_prompt);
        if (!icon) setIcon(d.icon);
        if (!color) setColor(d.color);
        setGranted({}); // 建议项（含写权限）默认不授予
      } else {
        setGenMsg({ text: r.error || "generate failed", ok: false });
      }
    } catch {
      setGenMsg({ text: "sidecar unavailable", ok: false });
    } finally {
      setGenBusy(false);
    }
  };

  const submit = async () => {
    if (busy || idErr) return;
    setBusy(true);
    setMsg(null);
    try {
      const base: Partial<AgentConfig> = {
        ...(id.trim() ? { id: id.trim() } : {}),
        name: name.trim(),
        description: duties.trim(),
        system_prompt: mode === "blank" ? "" : prompt.trim(),
        ...(icon ? { icon } : {}),
        ...(color ? { color } : {}),
        // 权限以确认为准：只有走过「描述生成」才带权限（只读基线 + 勾选项）；
        // 空白 / 模板沿用服务端默认。
        ...(draft ? { tools_allow: draftPermissions(draft, granted) } : {}),
      };
      const body = buildBody ? buildBody(base) : base;
      if (beforeSubmit && !(await beforeSubmit(body))) return;
      const r = await api.createAgent(body);
      if (r.ok && r.agent) {
        onCreated(r.agent);
      } else {
        const e = r as AgentApiError;
        setMsg({ text: e.code === "AGENT_EXISTS" ? t("exists") : e.error || "create failed", ok: false });
      }
    } catch {
      setMsg({ text: "sidecar unavailable", ok: false });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Shell title={labels?.title ?? t("title")} onClose={onClose} wide={mode === "describe"}>
      {labels?.hint && <p className="mt-0.5 text-[11px] leading-relaxed text-faint">{labels.hint}</p>}
      <div role="tablist" aria-label={t("modeLabel")} className="mt-3 flex flex-wrap gap-2">
        {(["blank", "template", "describe"] as const).map((m) => (
          <button
            key={m}
            role="tab"
            aria-selected={mode === m}
            data-new-agent-mode={m}
            type="button"
            onClick={() => setMode(m)}
            className={`min-h-[var(--ui-control-h)] rounded-lg border px-3 text-sm ${mode === m ? "border-violet/50 bg-violet/10 text-violet" : "border-line text-muted"}`}
          >
            {t(m)}
          </button>
        ))}
      </div>
      {mode === "template" && (
        <label className="mt-3 block text-xs text-muted">
          {t("template")}
          <select className="field mt-1 min-h-[var(--ui-control-h)]" value={template} onChange={(e) => pickTemplate(e.target.value)}>
            {AGENT_TEMPLATE_KEYS.map((k) => (
              <option key={k} value={k}>{t(`templates.${k}`)}</option>
            ))}
          </select>
        </label>
      )}
      {mode === "describe" && (
        <div className="mt-3 flex flex-col gap-2">
          <label className="block text-xs text-muted">
            {t("jobLabel")}
            <textarea
              className="field mt-1 min-h-20"
              rows={3}
              value={job}
              data-agent-job
              onChange={(e) => setJob(e.target.value)}
              placeholder={t("jobPlaceholder")}
            />
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void generate()}
              disabled={genBusy || !job.trim()}
              data-agent-generate
              className="min-h-[var(--ui-control-h)] rounded-lg border border-violet/50 px-3 text-sm text-violet disabled:opacity-50"
            >
              {genBusy ? t("generating") : t("generate")}
            </button>
            {draft && (
              <span className="text-xs text-violet" role="status" data-draft-preview="ready">
                {t("previewReady")}
              </span>
            )}
          </div>
          {genMsg && <p className="text-xs text-red" role="alert">{genMsg.text}</p>}
          {draft && (
            <fieldset className="rounded-lg border border-line px-3 py-2" data-draft-permissions>
              <legend className="px-1 text-xs text-muted">{t("permissions")}</legend>
              <p className="mb-1 text-[11px] text-faint">{t("permissionsNote")}</p>
              {draft.suggested_tools.length === 0 && <p className="text-[11px] text-faint">{t("noSuggestions")}</p>}
              {draft.suggested_tools.map((s) => (
                <label key={s.tool} className="flex min-h-[var(--ui-control-h)] cursor-pointer items-center gap-2 text-[var(--ui-font)] text-txt">
                  <input
                    type="checkbox"
                    className="h-4 w-4"
                    data-draft-tool={s.tool}
                    data-write={s.write ? "true" : "false"}
                    checked={!!granted[s.tool]}
                    onChange={(e) => setGranted((g) => ({ ...g, [s.tool]: e.target.checked }))}
                  />
                  <span className="font-mono text-xs">{s.tool}</span>
                  {s.write && <span className="rounded bg-amber-500/15 px-1.5 text-[11px] text-amber-700 dark:text-amber-400">{t("writeTool")}</span>}
                </label>
              ))}
            </fieldset>
          )}
        </div>
      )}
      {!extraFields && <div className="mt-3 flex items-start gap-2">
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded-lg" style={{ color: agentHex(color || "blue"), background: agentHex(color || "blue") + "1a" }}>
          <AgentIcon name={icon || "terminal"} className="h-4 w-4" />
        </span>
        <IconDesigner icon={icon || "terminal"} color={color || "blue"} onChange={v => { setIcon(v.icon); setColor(v.color); }} />
      </div>}
      <div className="mt-3 grid grid-cols-2 gap-2">
        <label className="block text-xs text-muted">
          {t("nameLabel")}
          <input autoFocus={mode !== "describe"} className="field mt-1 min-h-[var(--ui-control-h)]" value={name} data-agent-name onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="block text-xs text-muted">
          {t("idLabel")}
          <input className="field mt-1 min-h-[var(--ui-control-h)]" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} aria-invalid={!!idErr} aria-describedby={`${uid}-id`} />
        </label>
      </div>
      <p id={`${uid}-id`} className={`mt-1 text-[11px] ${idErr ? "text-red" : "text-faint"}`}>
        {t("idHint")}
      </p>
      <label className="mt-2 block text-xs text-muted">
        {t("duties")}
        <input className="field mt-1 min-h-[var(--ui-control-h)]" value={duties} onChange={(e) => setDuties(e.target.value)} />
      </label>
      {mode !== "blank" && (
        <label className="mt-2 block text-xs text-muted">
          {t("persona")}
          <textarea className="field mt-1 min-h-24" rows={4} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
        </label>
      )}
      {extraFields}
      {msg && <p className="mt-2 text-xs text-red" role="alert">{msg.text}</p>}
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <button type="button" onClick={onClose} data-new-agent-cancel className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt">
          {cancelLabel}
        </button>
        <button type="button" onClick={() => void submit()} disabled={busy || !!idErr || !name.trim()} data-new-agent-submit className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-4 text-[var(--ui-font)] font-medium text-white disabled:opacity-50">
          {busy ? submittingLabel : submitLabel}
        </button>
      </div>
    </Shell>
  );
}

// ---------------- 复制 ----------------

export function CloneAgentDialog({
  src,
  onClose,
  onDone,
}: {
  src: AgentConfig;
  onClose: () => void;
  onDone: (copy: AgentConfig) => void;
}) {
  const t = useTranslations("settings.agents.dir.cloneDlg");
  const [name, setName] = useState(`${src.name} (copy)`);
  const [id, setId] = useState("");
  const [opts, setOpts] = useState({ tools: false, connectors: false, subagentModels: false });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Feedback | null>(null);
  const idErr = id.trim() ? agentIdError(id) : null;
  const hasBindings = Object.keys(src.subagent_models ?? {}).length > 0;

  const submit = async () => {
    if (busy || idErr) return;
    setBusy(true);
    setMsg(null);
    try {
      const r = await api.cloneAgent(src.id, cloneRequestBody(src, opts, id, name));
      if (r.ok && r.agent) onDone(r.agent);
      else {
        const e = r as AgentApiError;
        setMsg({ text: e.code === "AGENT_CLONE_INVALID" ? t("idTaken") : e.error || "clone failed", ok: false });
      }
    } catch {
      setMsg({ text: "sidecar unavailable", ok: false });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Shell title={t("title")} onClose={onClose} wide>
      <p className="mt-1 text-xs text-faint">{t("sourceTarget", { src: src.name })}</p>
      <div className="mt-3 grid grid-cols-2 gap-2">
        <label className="block text-xs text-muted">
          {t("nameLabel")}
          <input autoFocus className="field mt-1 min-h-[var(--ui-control-h)]" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="block text-xs text-muted">
          {t("idLabel")}
          <input className="field mt-1 min-h-[var(--ui-control-h)]" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} />
        </label>
      </div>
      <div className="mt-3 flex flex-col gap-1">
        <Check label={t("tools")} k="tools" v={opts.tools} set={(v) => setOpts((o) => ({ ...o, tools: v }))} />
        <Check label={t("connectors")} k="connectors" v={opts.connectors} set={(v) => setOpts((o) => ({ ...o, connectors: v }))} />
        <Check label={t("subagentModels")} k="subagentModels" v={opts.subagentModels} set={(v) => setOpts((o) => ({ ...o, subagentModels: v }))} />
        {!hasBindings && <p className="text-[11px] text-faint">0</p>}
      </div>
      <p className="mt-2 text-[11px] leading-relaxed text-faint">{t("privacy")}</p>
      {msg && <p className="mt-2 text-xs text-red" role="alert">{msg.text}</p>}
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={onClose} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt">
          {useTranslations("ui")("common.cancel")}
        </button>
        <button type="button" onClick={() => void submit()} disabled={busy || !!idErr} className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-4 text-[var(--ui-font)] font-medium text-white disabled:opacity-50">
          {busy ? t("confirm") + "…" : t("confirm")}
        </button>
      </div>
    </Shell>
  );
}

// ---------------- 归档 ----------------

export function ArchiveAgentDialog({
  agent,
  others,
  onClose,
  onDone,
}: {
  agent: AgentConfig;
  /** 其它可用智能体（供替换默认人）。 */
  others: AgentConfig[];
  onClose: () => void;
  onDone: (msg: string, ok: boolean) => void;
}) {
  const t = useTranslations("settings.agents.dir.archiveDlg");
  const [impact, setImpact] = useState<AgentImpact | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // 不预选：替换默认人是显式决定（P04-05「替换默认人」），未选时确认禁用。
  const [newDefault, setNewDefault] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let alive = true;
    api
      .getAgentImpact(agent.id)
      .then((r) => alive && setImpact(r))
      .catch(() => alive && setErr("impact unavailable"));
    return () => {
      alive = false;
    };
  }, [agent.id]);

  const groups = impact ? groupBlocks(impact.blocks) : {};
  const kindLabel: Record<string, string> = { running_session: t("runningSession"), schedule: t("schedule") };
  const blocked = !!impact && impact.blocks.length > 0;
  const needDefault = !!impact && impact.is_default;

  const submit = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const r = await api.archiveAgent(agent.id, needDefault ? newDefault : null);
      if (r.ok) onDone(t("done"), true);
      else {
        const e = r as AgentApiError;
        onDone(e.code === "AGENT_LAST_USABLE" ? t("lastUsable") : e.error || "archive failed", false);
      }
    } catch {
      onDone("sidecar unavailable", false);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Shell title={t("title", { name: agent.name })} onClose={onClose} wide>
      {err && <p className="mt-2 text-xs text-red" role="alert">{err}</p>}
      {!impact && !err && <p className="mt-2 text-xs text-faint" role="status">…</p>}
      {impact && (
        <div className="mt-2 flex flex-col gap-3 text-sm text-txt">
          {blocked && (
            <section className="rounded-lg border border-red/30 bg-red/5 px-3 py-2" role="alert" data-archive-blocked="true">
              <div className="font-medium">{t("blockedTitle")}</div>
              <ul className="mt-1 list-disc pl-5 text-xs">
                {Object.entries(groups).map(([kind, items]) =>
                  items.map((it) => (
                    <li key={`${kind}:${it.id}`}>
                      {kindLabel[kind] ?? kind} · {it.name || it.id}
                    </li>
                  )),
                )}
              </ul>
            </section>
          )}
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-xs">
            <dt className="text-faint">{t("sessions")}</dt><dd>{impact.sessions.length}</dd>
            <dt className="text-faint">{t("teams")}</dt><dd>{impact.teams.map((x) => x.name).join("、") || "—"}</dd>
            <dt className="text-faint">{t("workflows")}</dt><dd>{impact.workflows.map((x) => x.name).join("、") || "—"}</dd>
          </dl>
          {needDefault && (
            <label className="flex min-h-[var(--ui-control-h)] flex-col gap-1 text-xs text-muted">
              {t("defaultReplace")}
              <select className="field min-h-[var(--ui-control-h)]" value={newDefault} onChange={(e) => setNewDefault(e.target.value)} disabled={!others.length} data-archive-replacement>
                {/* 显式占位：不预选任何人，选项显示与「确认禁用」一致 */}
                <option value="">{t("pickReplacement")}</option>
                {others.map((o) => (
                  <option key={o.id} value={o.id}>{o.name} (@{o.id})</option>
                ))}
              </select>
            </label>
          )}
          <p className="text-[11px] text-faint">{t("note")}</p>
          <div className="flex justify-end gap-2">
            <button type="button" onClick={onClose} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt">{t("cancel")}</button>
            <button
              type="button"
              disabled={blocked || busy || (needDefault && !newDefault)}
              onClick={() => void submit()}
              title={blocked ? t("blockedTitle") : undefined}
              className="min-h-[var(--ui-control-h)] rounded-lg bg-red px-4 text-[var(--ui-font)] font-medium text-white disabled:opacity-50"
            >
              {t("confirm")}
            </button>
          </div>
        </div>
      )}
    </Shell>
  );
}

// ---------------- 版本冲突 ----------------

export function RevisionConflictDialog({
  agent,
  mine,
  onReload,
  onCancel,
}: {
  agent: AgentConfig;
  mine: Record<string, unknown>;
  /** 载入最新版本：放弃我的修改，重新读取服务端值。 */
  onReload: () => void;
  /** 保留我的草稿并留在当前页签（之后可复制草稿再重试）。 */
  onCancel: () => void;
}) {
  const t = useTranslations("settings.agents.dir.conflict");
  const tc = useTranslations("settings.agents.dir.identity");
  const diff = revisionDiff(mine, agent);
  return (
    <Shell title={t("title")} onClose={onCancel} wide>
      <p className="mt-1 text-xs text-muted">{t("body", { rev: agent.revision ?? 0 })}</p>
      <table className="mt-3 w-full text-xs" data-conflict-diff>
        <thead>
          <tr className="text-left text-faint">
            <th className="py-1 pr-2 font-medium">{t("field")}</th>
            <th className="py-1 pr-2 font-medium">{t("mine")}</th>
            <th className="py-1 font-medium">{t("theirs")}</th>
          </tr>
        </thead>
        <tbody>
          {diff.map((d) => (
            <tr key={d.field} className="align-top">
              <td className="py-1 pr-2 font-mono text-txt">{d.field}</td>
              <td className="max-w-[10rem] break-all py-1 pr-2 text-txt">{JSON.stringify(d.mine)}</td>
              <td className="max-w-[10rem] break-all py-1 text-muted">{JSON.stringify(d.theirs)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mt-2 text-[11px] text-faint">{tc("unsavedBody", { name: agent.name })}</p>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={onCancel} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt">
          {tc("cancel")}
        </button>
        <button type="button" autoFocus onClick={onReload} className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-4 text-[var(--ui-font)] font-medium text-white">
          {t("reload")}
        </button>
      </div>
    </Shell>
  );
}
