"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { SkillImportedRow, SkillInstallScript, SkillIntegrity, SkillSummary } from "@/lib/types";
import {
  gateBadgeKey,
  groupInstallScripts,
  scanBadgeKey,
  skillGateStatus,
  skillNeedsGateAction,
  sourceBadgeKey,
} from "./skillGate";
import type { AgentConfig, SessionMeta } from "@/lib/types";

type Role = Pick<AgentConfig, "id" | "name" | "archived" | "archived_at">;

export function skillImportContext(
  agents: Role[],
  sessions: Pick<SessionMeta, "id" | "agent_id" | "remote_peer">[],
  sessionId: string | null,
  draftId: string | null,
) {
  const available = agents.filter((a) => a.id.trim() && !a.archived && !a.archived_at);
  const session = sessions.find((s) => s.id === sessionId);
  // An unresolved or remote session must never inherit a previous draft's role.
  const id = sessionId ? (session?.remote_peer ? null : session?.agent_id) : draftId;
  const current = available.find((a) => a.id === id);
  return { available, current, key: JSON.stringify([sessionId, id, current?.id]) };
}

function roleLabel(role: Role) {
  return `${role.name} (${role.id})`;
}

interface PendingCard {
  name: string;
  scripts: SkillInstallScript[];
  scan?: SkillIntegrity["scan"];
}

/** 静态扫描结果（只显示命中分类与位置，不回显凭据原文）。 */
function ScanFindings({ scan }: { scan?: SkillIntegrity["scan"] }) {
  const t = useTranslations("settings.skills");
  const findings = scan?.findings ?? [];
  if (!findings.length) return null;
  return (
    <ul className="mt-1 space-y-0.5 text-[11px]" data-testid="skill-scan-findings">
      {findings.slice(0, 8).map((f, i) => (
        <li
          key={`${f.file}-${f.line ?? 0}-${f.category}-${i}`}
          className={f.severity === "high" ? "text-red-600 night:text-red-300" : "text-amber-800 night:text-amber-200"}
        >
          {f.severity === "high"
            ? t("gate.severity.high")
            : f.severity === "medium"
              ? t("gate.severity.medium")
              : t("gate.severity.low")}{" "}
          · {f.file}
          {f.line ? `:${f.line}` : ""} — {f.detail}
        </li>
      ))}
    </ul>
  );
}

/** 安装确认卡：安装脚本逐条列出（默认不执行、默认不勾选），用户勾选后才记录批准。 */
export function ConfirmPanel({
  name,
  scripts,
  scan,
  initialApproved,
  busy,
  onConfirm,
}: {
  name: string;
  scripts: SkillInstallScript[];
  scan?: SkillIntegrity["scan"];
  initialApproved?: string[];
  busy?: boolean;
  onConfirm: (approved: string[]) => void;
}) {
  const t = useTranslations("settings.skills");
  const groups = groupInstallScripts(scripts);
  const [checked, setChecked] = useState<Record<string, boolean>>(() => {
    const init: Record<string, boolean> = {};
    for (const p of initialApproved ?? []) init[p] = true;
    return init;
  });
  return (
    <div
      className="mt-2 rounded-lg border border-amber-500/40 bg-card2 p-2"
      data-testid={`skill-confirm-${name}`}
    >
      <div className="text-xs font-medium text-txt">{t("gate.confirmTitle", { name })}</div>
      {groups.length > 0 ? (
        <>
          <div className="mt-1 text-[11px] text-muted">{t("gate.scriptsHint")}</div>
          <ul className="mt-1 space-y-1">
            {groups.map((g) => (
              <li key={g.path} className="flex items-start gap-2 text-xs">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={!!checked[g.path]}
                  onChange={(e) => setChecked((c) => ({ ...c, [g.path]: e.target.checked }))}
                  aria-label={t("gate.approveScript", { path: g.path })}
                />
                <span className="break-all font-mono text-[11px] text-txt">{g.path}</span>
                <span className="text-[10px] text-faint">
                  {g.entries[0].kind === "file"
                    ? t("gate.kind.file")
                    : g.entries[0].kind === "package_script"
                      ? t("gate.kind.package_script")
                      : t("gate.kind.skill_md")}
                </span>
              </li>
            ))}
          </ul>
        </>
      ) : (
        <div className="mt-1 text-[11px] text-muted">{t("gate.noScripts")}</div>
      )}
      <ScanFindings scan={scan} />
      <button
        onClick={() => onConfirm(groups.map((g) => g.path).filter((p) => checked[p]))}
        disabled={busy}
        className="mt-2 rounded-lg bg-violet px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
      >
        {t("gate.confirmEnable")}
      </button>
    </div>
  );
}

export function SkillsSettings() {
  const g = useGinno();
  const t = useTranslations("settings.skills");
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [name, setName] = useState("");
  const [body, setBody] = useState("");
  const [msg, setMsg] = useState("");
  const [importPath, setImportPath] = useState("");
  const { available, current, key } = skillImportContext(
    g.agents, g.sessions, g.activeSessionId, g.draftAgentId ?? g.agentHomeId,
  );
  const [selection, setSelection] = useState<{
    key: string;
    target: "global" | "agent";
    agentId?: string;
    overwrite?: boolean;
  } | null>(null);
  const agent = available.find((a) => a.id === selection?.agentId);
  // Reset before commit, including when a manually chosen role is archived.
  if (selection && (selection.key !== key || (selection.agentId && !agent))) {
    setSelection(null);
  }
  const [importMsg, setImportMsg] = useState("");
  const [importBusy, setImportBusy] = useState(false);
  const [pendingCards, setPendingCards] = useState<PendingCard[]>([]);
  const [openConfirm, setOpenConfirm] = useState<string | null>(null);
  const [busyName, setBusyName] = useState<string | null>(null);
  const [gateMsg, setGateMsg] = useState("");

  const load = () => {
    api.listSkills().then(setSkills).catch(() => {});
  };
  useEffect(() => {
    load();
  }, []);

  async function create() {
    const r = await api.createSkill({ name: name.trim(), body });
    setMsg(r.ok ? t("created") : t("createError", { error: r.error || "" }));
    if (r.ok) {
      setName("");
      setBody("");
      load();
      g.reloadSkills(); // slash menu of any open chat picks it up immediately
    }
  }
  async function del(n: string) {
    await api.deleteSkill(n);
    load();
    g.reloadSkills();
  }

  async function confirm(name: string, approved: string[], fromImport = false) {
    setBusyName(name);
    setGateMsg("");
    try {
      const r = await api.confirmSkill(name, approved);
      if (!r.ok) {
        setGateMsg(t("gate.confirmFailed", { error: r.error || "" }));
        return;
      }
      if (fromImport) setPendingCards((cards) => cards.filter((c) => c.name !== name));
      setOpenConfirm(null);
      load();
      g.reloadSkills();
    } finally {
      setBusyName(null);
    }
  }

  async function onImport() {
    if (importBusy || !selection || selection.key !== key) return;
    const exclusive = selection.target === "agent";
    if (exclusive && !agent) return;
    const scope = agent ? t("agentScope", { agent: roleLabel(agent) }) : t("global");
    const p = importPath.trim();
    if (!p) {
      setImportMsg(t("enterPath"));
      return;
    }
    setImportBusy(true);
    setImportMsg("");
    setGateMsg("");
    try {
      const r = await api.importSkillsDir(p, agent
        ? { target: "agent", agent_id: agent.id }
        : !!selection.overwrite);
      const imported = r.imported?.length ?? 0;
      const pending: SkillImportedRow[] = (r.imported ?? []).filter(x => x.requires_confirmation);
      if (!agent) setPendingCards(pending.map(x => ({ name: x.name, scripts: x.install_scripts || [], scan: x.scan })));
      const skipped = r.skipped ?? [];
      const errors = r.errors ?? [];
      const mismatch = (r.target && r.target !== selection.target) || (r.agent_id && r.agent_id !== agent?.id);
      const result = t("importResult", { scanned: r.scanned ?? 0, imported }) +
        (skipped.length ? t("importSkipped", { count: skipped.length }) : "") +
        (errors.length ? t("importFailedCount", { count: errors.length }) : "");
      setImportMsg([
        mismatch ? t("scopeMismatch", { scope: r.agent_id || r.target || "" }) : scope,
        !r.ok && (r.error || (typeof r.detail === "string" && r.detail) || t("importFailed")),
        (r.ok || imported > 0) && result,
        pending.length > 0 && t("gate.pendingCount", { count: pending.length }),
        ...skipped.map(({ name, reason }) => t("skipReason", {
          name, reason: reason === "exists" ? t("exists") : reason,
        })),
        ...errors.map(({ name, error }) => t("errorReason", { name, error })),
        agent && !mismatch && imported > 0 && t("manageExclusive", { agent: roleLabel(agent) }),
      ].filter(Boolean).join("\n"));
      if (imported > 0) {
        if (!agent || mismatch) load();
        g.reloadSkills();
      }
    } catch (error) {
      setImportMsg([scope, t("importFailed"), error instanceof Error && error.message].filter(Boolean).join("\n"));
    } finally {
      setImportBusy(false);
    }
  }

  return (
    <div className="px-8 py-7">
      <h2 className="text-lg font-semibold text-txt">{t("title")}</h2>
      <p className="mt-1 text-sm text-muted">{t("description")}</p>
      {gateMsg && (
        <div className="mt-2 text-xs text-red-600 night:text-red-300" role="alert">
          {gateMsg}
        </div>
      )}
      <div className="mt-4 space-y-2">
        {skills.map((s) => {
          const status = skillGateStatus(s);
          const badge = gateBadgeKey(status);
          const srcBadge = sourceBadgeKey(s.source_kind, s.builtin);
          const scanKey = scanBadgeKey(s.integrity?.scan?.grade);
          const groups = groupInstallScripts(s.integrity?.install_scripts);
          const approved = new Set(s.integrity?.approved_scripts ?? []);
          const needs = skillNeedsGateAction(s);
          return (
            <div key={s.name} className="rounded-xl border border-line bg-card p-3" data-testid={`skill-row-${s.name}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-sm text-violet">/{s.name}</span>
                {s.builtin && (
                  <span className="pill border border-violet/40 bg-violet/10 text-violet">{t("builtIn")}</span>
                )}
                {srcBadge && (
                  <span className="pill border border-line2 text-muted">{t(srcBadge)}</span>
                )}
                <span className="pill border border-line2 text-muted">{s.trigger}</span>
                {scanKey && (
                  <span
                    className={`pill border ${
                      s.integrity?.scan?.grade === "high"
                        ? "border-red-500/50 text-red-600 night:text-red-300"
                        : "border-amber-500/50 text-amber-800 night:text-amber-200"
                    }`}
                  >
                    {t(scanKey)}
                  </span>
                )}
                {badge && (
                  <span
                    className={`pill border ${
                      status === "changed"
                        ? "border-red-500/50 text-red-600 night:text-red-300"
                        : "border-amber-500/50 text-amber-800 night:text-amber-200"
                    }`}
                  >
                    {t(badge)}
                  </span>
                )}
                <div className="ml-auto flex items-center gap-2">
                  {needs && (
                    <button
                      onClick={() => setOpenConfirm(openConfirm === s.name ? null : s.name)}
                      className="text-xs font-medium text-violet hover:opacity-80"
                    >
                      {t(status === "pending" ? "gate.confirm" : "gate.review")}
                    </button>
                  )}
                  {s.builtin ? (
                    <span className="text-xs text-faint" title={t("builtInNoDelete")}>{t("builtIn")}</span>
                  ) : (
                    <button onClick={() => del(s.name)} className="text-xs text-faint hover:text-red">
                      {t("delete")}
                    </button>
                  )}
                </div>
              </div>
              <div className="selectable mt-1 text-xs text-muted">{s.description}</div>
              {s.tools.length > 0 && (
                <div className="mt-1 text-[11px] text-faint">{t("toolsLabel", { tools: s.tools.join(", ") })}</div>
              )}
              {groups.length > 0 && (
                <div className="mt-1 text-[11px] text-faint">
                  {t("gate.scriptsLabel")}
                  {": "}
                  {groups
                    .map((gr) => `${gr.path} (${approved.has(gr.path) ? t("gate.approved") : t("gate.unapproved")})`)
                    .join(", ")}
                </div>
              )}
              <ScanFindings scan={s.integrity?.scan} />
              {openConfirm === s.name && (
                <ConfirmPanel
                  name={s.name}
                  scripts={s.integrity?.install_scripts ?? []}
                  scan={s.integrity?.scan}
                  initialApproved={s.integrity?.approved_scripts ?? []}
                  busy={busyName === s.name}
                  onConfirm={(ap) => confirm(s.name, ap)}
                />
              )}
            </div>
          );
        })}
        {skills.length === 0 && <div className="text-xs text-faint">{t("empty")}</div>}
      </div>

      <div className="mt-5 rounded-xl border border-line bg-card p-3">
        <div className="mb-2 text-sm font-medium text-txt">{t("importTitle")}</div>
        <p className="mb-2 text-xs text-muted">
          {t.rich("importHelp", {
            code: (chunks) => <code className="text-txt">{chunks}</code>,
          })}
        </p>
        <fieldset disabled={importBusy} className="mb-3 min-w-0 space-y-2 text-xs text-muted">
          <legend className="font-medium text-txt">{t("installTarget")}</legend>
          <div className="flex flex-wrap gap-3">
            <label className="flex items-center gap-2">
              <input type="radio" name="skill-target" value="global" checked={selection?.target === "global"}
                onChange={() => { setSelection({ key, target: "global" }); setImportMsg(""); }} />
              {t("global")}
            </label>
            <label className="flex min-w-0 items-center gap-2 break-all">
              <input type="radio" name="skill-target" value="agent" checked={selection?.target === "agent"}
                onChange={() => { setSelection({ key, target: "agent", agentId: current?.id }); setImportMsg(""); }} />
              {t("currentAgent")}{current && ` · ${roleLabel(current)}`}
            </label>
          </div>
          {selection?.target === "global" && (
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={!!selection.overwrite}
                onChange={(e) => setSelection({ ...selection, overwrite: e.target.checked })} />
              {t("overwriteLabel")}
            </label>
          )}
          {selection?.target === "agent" && (
            <>
              {!current && (available.length ? (
                <select className="field w-full" aria-label={t("chooseAgent")} value={agent?.id ?? ""}
                  onChange={(e) => { setSelection({ ...selection, agentId: e.target.value }); setImportMsg(""); }}>
                  <option value="">{t("chooseAgent")}</option>
                  {available.map((a) => <option key={a.id} value={a.id}>{roleLabel(a)}</option>)}
                </select>
              ) : <p>{t("noAgents")}</p>)}
              <p>{t("exclusiveHint")}</p>
            </>
          )}
        </fieldset>
        <div className="flex gap-2">
          <input
            className="field min-w-0 flex-1"
            placeholder={t("importPlaceholder")}
            disabled={importBusy}
            value={importPath}
            onChange={(e) => { setImportPath(e.target.value); setImportMsg(""); }}
          />
          <button
            onClick={onImport}
            disabled={importBusy || !selection || (selection.target === "agent" && !agent)}
            className="rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
          >
            {t("importButton")}
          </button>
        </div>
        {importMsg && <div role="status" className="selectable mt-2 whitespace-pre-wrap break-words text-xs text-violet">{importMsg}</div>}
        {pendingCards.length > 0 && (
          <div className="mt-2 space-y-1" data-testid="skill-pending-imports">
            {pendingCards.map((c) => (
              <ConfirmPanel
                key={`import-${c.name}`}
                name={c.name}
                scripts={c.scripts}
                scan={c.scan}
                busy={busyName === c.name}
                onConfirm={(ap) => confirm(c.name, ap, true)}
              />
            ))}
          </div>
        )}
      </div>

      <div className="mt-5 rounded-xl border border-line bg-card p-3">
        <div className="mb-2 text-sm font-medium text-txt">{t("newTitle")}</div>
        <input
          className="field mb-2"
          placeholder={t("namePlaceholder")}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <textarea
          className="field mb-2 font-mono text-xs"
          rows={6}
          placeholder={t("bodyPlaceholder")}
          value={body}
          onChange={(e) => setBody(e.target.value)}
        />
        <div className="flex items-center gap-3">
          <button onClick={create} className="rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white">
            {t("createButton")}
          </button>
          {msg && <span className="text-xs text-muted">{msg}</span>}
        </div>
      </div>
    </div>
  );
}
