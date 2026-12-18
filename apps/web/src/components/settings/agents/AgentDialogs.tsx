"use client";

// 智能体目录的对话框：新建（空白 / 模板）、复制、归档、版本冲突（P04-01/03/05/06）。
// 统一用仓库的模态惯例：role=dialog + aria-modal、初始焦点在安全动作、Esc 关闭、
// 关闭后焦点回触发项（ConfirmModal 已实现；自定义弹窗沿用 useEscClose + autoFocus）。

import { useEffect, useId, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { AgentApiError, AgentImpact } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import { useEscClose } from "@/components/team/useEscClose";
import { agentIdError, cloneRequestBody, groupBlocks, revisionDiff } from "@/lib/agents/agentDirectory";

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
  useEffect(() => {
    ref.current?.focus();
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
        className={`flex max-h-[86vh] w-full flex-col rounded-xl border border-line bg-card p-4 shadow-2xl outline-none ${wide ? "max-w-xl" : "max-w-md"}`}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="text-sm font-semibold text-txt">{title}</div>
        {children}
      </div>
    </div>
  );
}

const Check = ({ label, k, v, set }: { label: string; k: string; v: boolean; set: (v: boolean) => void }) => (
  <label className="flex min-h-11 cursor-pointer items-center gap-2 text-sm text-txt">
    <input type="checkbox" className="h-4 w-4" checked={v} onChange={(e) => set(e.target.checked)} data-clone-opt={k} />
    {label}
  </label>
);

// ---------------- 新建（空白 / 模板）----------------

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

export function NewAgentDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (a: AgentConfig) => void;
}) {
  const t = useTranslations("settings.agents.dir.create");
  const [mode, setMode] = useState<"blank" | "template">("blank");
  const [template, setTemplate] = useState("general");
  const [name, setName] = useState("");
  const [id, setId] = useState("");
  const [duties, setDuties] = useState("");
  const [prompt, setPrompt] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<Feedback | null>(null);
  // 模板内容按当前界面语言填充（可编辑）；只是起点，不是自动创建。
  const locale = useLocale();
  const idErr = id.trim() ? agentIdError(id) : null;
  const uid = useId();

  const pickTemplate = (k: string) => {
    setTemplate(k);
    const tpl = AGENT_TEMPLATES[k]?.[locale === "zh-CN" ? "zh" : "en"];
    if (tpl) {
      setDuties(tpl.description);
      setPrompt(tpl.system_prompt);
    }
  };

  const submit = async () => {
    if (busy || idErr) return;
    setBusy(true);
    setMsg(null);
    try {
      const r = await api.createAgent({
        ...(id.trim() ? { id: id.trim() } : {}),
        name: name.trim(),
        description: duties.trim(),
        system_prompt: mode === "template" ? prompt.trim() : "",
      });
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
    <Shell title={t("title")} onClose={onClose}>
      <div role="tablist" className="mt-3 flex gap-2">
        {(["blank", "template"] as const).map((m) => (
          <button
            key={m}
            role="tab"
            aria-selected={mode === m}
            type="button"
            onClick={() => setMode(m)}
            className={`min-h-11 rounded-lg border px-3 text-sm ${mode === m ? "border-violet/50 bg-violet/10 text-violet" : "border-line text-muted"}`}
          >
            {t(m)}
          </button>
        ))}
      </div>
      {mode === "template" && (
        <label className="mt-3 block text-xs text-muted">
          {t("template")}
          <select className="field mt-1 min-h-11" value={template} onChange={(e) => pickTemplate(e.target.value)}>
            {AGENT_TEMPLATE_KEYS.map((k) => (
              <option key={k} value={k}>{t(`templates.${k}`)}</option>
            ))}
          </select>
        </label>
      )}
      <div className="mt-3 grid grid-cols-2 gap-2">
        <label className="block text-xs text-muted">
          {t("nameLabel")}
          <input autoFocus className="field mt-1 min-h-11" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="block text-xs text-muted">
          {t("idLabel")}
          <input className="field mt-1 min-h-11" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} aria-invalid={!!idErr} aria-describedby={`${uid}-id`} />
        </label>
      </div>
      <p id={`${uid}-id`} className={`mt-1 text-[11px] ${idErr ? "text-red" : "text-faint"}`}>
        {idErr ? t("idHint") : t("idHint")}
      </p>
      <label className="mt-2 block text-xs text-muted">
        {t("duties")}
        <input className="field mt-1 min-h-11" value={duties} onChange={(e) => setDuties(e.target.value)} />
      </label>
      {mode === "template" && (
        <label className="mt-2 block text-xs text-muted">
          {t("persona")}
          <textarea className="field mt-1 min-h-24" rows={4} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
        </label>
      )}
      {msg && <p className="mt-2 text-xs text-red" role="alert">{msg.text}</p>}
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={onClose} className="min-h-11 rounded-lg border border-line px-4 text-sm text-txt">
          {useTranslations("ui")("common.cancel")}
        </button>
        <button type="button" onClick={() => void submit()} disabled={busy || !!idErr || !name.trim()} className="min-h-11 rounded-lg bg-violet px-4 text-sm font-medium text-white disabled:opacity-50">
          {busy ? t("creating") : t("create")}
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
          <input autoFocus className="field mt-1 min-h-11" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="block text-xs text-muted">
          {t("idLabel")}
          <input className="field mt-1 min-h-11" value={id} onChange={(e) => setId(e.target.value.toLowerCase())} />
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
        <button type="button" onClick={onClose} className="min-h-11 rounded-lg border border-line px-4 text-sm text-txt">
          {useTranslations("ui")("common.cancel")}
        </button>
        <button type="button" onClick={() => void submit()} disabled={busy || !!idErr} className="min-h-11 rounded-lg bg-violet px-4 text-sm font-medium text-white disabled:opacity-50">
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
            <label className="flex min-h-11 flex-col gap-1 text-xs text-muted">
              {t("defaultReplace")}
              <select className="field min-h-11" value={newDefault} onChange={(e) => setNewDefault(e.target.value)} disabled={!others.length}>
                {others.map((o) => (
                  <option key={o.id} value={o.id}>{o.name} (@{o.id})</option>
                ))}
              </select>
            </label>
          )}
          <p className="text-[11px] text-faint">{t("note")}</p>
          <div className="flex justify-end gap-2">
            <button type="button" onClick={onClose} className="min-h-11 rounded-lg border border-line px-4 text-sm text-txt">{t("cancel")}</button>
            <button
              type="button"
              disabled={blocked || busy || (needDefault && !newDefault)}
              onClick={() => void submit()}
              title={blocked ? t("blockedTitle") : undefined}
              className="min-h-11 rounded-lg bg-red px-4 text-sm font-medium text-white disabled:opacity-50"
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
        <button type="button" onClick={onCancel} className="min-h-11 rounded-lg border border-line px-4 text-sm text-txt">
          {tc("cancel")}
        </button>
        <button type="button" autoFocus onClick={onReload} className="min-h-11 rounded-lg bg-violet px-4 text-sm font-medium text-white">
          {t("reload")}
        </button>
      </div>
    </Shell>
  );
}
