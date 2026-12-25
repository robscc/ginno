"use client";

/**
 * 智能体技能面板（agent-product-review v1.3 §5 / P05 独立技能）。
 *
 * 面板自己读取与保存（GET/PUT
 * /api/agents/{id}/skills），设置外壳由别处接入。不改 AgentsSettings。
 *
 * 展示契约（P05 显示验收）：
 * - 三种模式单选；「继承全部 / 关闭可选技能」下手动勾选禁用（有文字说明）；
 * - 零项空态与加载中分开；豁免内置项单列；
 * - 同名项同时显示来源与版本；缺失项保留原选择并提示重绑；灰色原因可见；
 * - 状态不只靠颜色表达（文字徽标）；依赖缺口紧邻技能行并指明权限入口；
 * - 确认发布前不显示发布成功；重名提示贴近名称。
 *
 * 无障碍：原生 radio/checkbox（可键盘操作），对话框初始焦点落在「取消」、Esc
 * 关闭、关闭后焦点回到触发按钮；窄屏下工具栏换行、行内三段折叠为单列。
 */
import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { langOf, memoryCatalog } from "@/lib/memoryP1Panel";
import { useLocale, useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/api/agentSkills";
import { confirmSkill } from "@/lib/api/workspace";
import { ConfirmPanel } from "./SkillsSettings";
import { restoreNewlines } from "./AgentSkillsPanel.document";
import { previewSkills } from "./AgentSkillsPanel.preview";
import { refBound } from "@/lib/api/agentSkills";
import type {
  AgentSkillItem,
  AgentSkillsView,
  PublishPreview,
  SkillPolicy,
  SkillPolicyMode,
  SkillRef,
  StaleRef,
} from "@/lib/api/agentSkills";

export interface AgentSkillsPanelProps {
  onDirtyChange?: (dirty: boolean) => void;
  onAgentSaved?: (agentId: string) => void;
  agentId: string;
}

type LoadState = "loading" | "ready" | "failed";
type Msg = { text: string; ok: boolean; conflict?: boolean } | null;

const MODES: SkillPolicyMode[] = ["inherit", "selected", "none"];

function samePolicy(a: SkillPolicy | null, b: SkillPolicy | null): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

function refOf(item: AgentSkillItem): SkillRef {
  const ref: SkillRef = { scope: item.scope, source_id: item.source_id, name: item.name };
  if (item.version) ref.version = item.version;
  return ref;
}

function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "ok" | "off" | "warn" }) {
  const cls =
    tone === "ok"
      ? "border-emerald-500/40 text-emerald-700 night:text-emerald-300"
      : tone === "off"
        ? "border-line2 text-muted"
        : tone === "warn"
          ? "border-amber-500/50 text-amber-800 night:text-amber-200"
          : "border-line2 text-txt";
  return (
    <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[11px] leading-4 ${cls}`}>
      {children}
    </span>
  );
}

export default function AgentSkillsPanel(props: AgentSkillsPanelProps) {
  // 切换角色后，旧请求的回包只更新旧实例，不能覆盖新角色的草稿。
  return <AgentSkillsEditor key={props.agentId} {...props} />;
}

function AgentSkillsEditor({ agentId, onDirtyChange, onAgentSaved }: AgentSkillsPanelProps) {
  const t = useTranslations("settings.agentSkills");
  const ts = useTranslations("settings.agents.studio");
  const messages = memoryCatalog[langOf(useLocale())].agentSkills;
  function failure(result: { code?: string; error: string }) {
    switch (result.code) {
      case "AGENT_ARCHIVED":
        return messages.archived;
      case "AGENT_REVISION_CONFLICT":
        return messages.agentChanged;
      case "SKILL_EXISTS":
        return messages.nameTaken;
      case "SKILL_REVISION_CONFLICT":
        return messages.skillChanged;
      case "PUBLISH_CHANGED":
        return messages.previewChanged;
      default:
        return result.error || messages.failed;
    }
  }
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState("");
  const [status, setStatus] = useState("");
  const g = useGinno();
  const [view, setView] = useState<AgentSkillsView | null>(null);
  const [load, setLoad] = useState<LoadState>("loading");
  const [policy, setPolicy] = useState<SkillPolicy | null>(null);
  // 刷新专属列表不改变未保存策略的基准版本。
  const [saved, setSaved] = useState<{ policy: SkillPolicy; revision: number } | null>(null);
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<Msg>(null);
  // 专属技能表单
  const [exName, setExName] = useState("");
  const [exBody, setExBody] = useState("");
  const [exEditing, setExEditing] = useState<api.ExclusiveSkillRow | null>(null);
  const [exBusy, setExBusy] = useState(false);
  const [exMsg, setExMsg] = useState<Msg>(null);
  const [exShowForm, setExShowForm] = useState(false);
  const [deleteName, setDeleteName] = useState<string | null>(null);
  // 发布
  const [publish, setPublish] = useState<{ name: string; preview: PublishPreview; overwrite: boolean; busy: boolean; error: string | null } | null>(null);
  const publishTrigger = useRef<HTMLElement | null>(null);
  const cancelBtn = useRef<HTMLButtonElement | null>(null);
  const radios = useId();
  const secOptional = useId();
  const secBuiltin = useId();
  const secStale = useId();
  const secEx = useId();

  const applyView = useCallback((v: AgentSkillsView) => {
    setView(v);
    setPolicy(v.policy);
    setSaved({ policy: v.policy, revision: v.agent.revision });
    setMsg(null);
  }, []);

  const dirty = policy !== null && !samePolicy(policy, saved?.policy ?? null);
  const preview = dirty && view && policy ? previewSkills(view, policy) : null;
  const items = preview?.items ?? view?.items ?? [];
  const staleRefs = preview?.stale ?? view?.stale_refs ?? [];
  const editing = exShowForm && (exEditing ? exBody !== exEditing.raw
    : !!exName || exBody !== t("exclusive.template"));
  useEffect(() => { onDirtyChange?.(dirty || editing); }, [dirty, editing, onDirtyChange]);

  const reload = useCallback(async (discardPolicy = false) => {
    setLoad("loading");
    try {
      const next = await api.getAgentSkills(agentId);
      if (dirty && !discardPolicy) setView(next);
      else applyView(next);
      setLoad("ready");
    } catch {
      setLoad("failed");
    }
  }, [agentId, applyView, dirty]);

  useEffect(() => {
    let live = true;
    api.getAgentSkills(agentId)
      .then((v) => { if (live) { applyView(v); setLoad("ready"); } })
      .catch(() => { if (live) setLoad("failed"); });
    return () => { live = false; };
  }, [agentId, applyView]);

  function changeMode(mode: SkillPolicyMode) {
    if (!policy || !view || mode === policy.mode) return;
    if (mode === "selected" && policy.refs.length === 0) {
      // 切到「仅选中」时预选当前可用集合：不因为切换而凭空少技能。
      const current = items.filter((i) => i.status === "visible").map(refOf);
      setPolicy({ ...policy, mode, refs: current });
      return;
    }
    setPolicy({ ...policy, mode });
  }

  function toggle(item: AgentSkillItem, on: boolean) {
    if (!policy) return;
    const ref = refOf(item);
    // 同名多来源：勾选一个即替换该名字的其它绑定（命令只解析唯一绑定）。
    const rest = policy.refs.filter((r) => r.name !== item.name);
    setPolicy({ ...policy, refs: on ? [...rest, ref] : rest });
  }

  function setDenied(name: string, on: boolean) {
    if (!policy) return;
    const deny = new Set(policy.deny);
    if (on) deny.add(name); else deny.delete(name);
    setPolicy({ ...policy, deny: [...deny].sort() });
  }

  function rebind(stale: StaleRef, target: { scope: SkillRef["scope"]; source_id: string }) {
    if (!policy) return;
    const rest = policy.refs.filter((r) => r.name !== stale.name);
    setPolicy({ ...policy, refs: [...rest, { scope: target.scope, source_id: target.source_id, name: stale.name }] });
  }

  function removeRef(name: string) {
    if (!policy) return;
    setPolicy({ ...policy, refs: policy.refs.filter((r) => r.name !== name) });
  }

  async function save() {
    if (!policy || !saved || saving) return;
    setSaving(true);
    try {
      const r = await api.putAgentSkillsPolicy(agentId, policy, saved.revision);
      if (r.ok && r.view) {
        applyView(r.view);
        setMsg({ text: t("saved"), ok: true });
        onAgentSaved?.(agentId);
        void g.reloadAgents();
      } else {
        setMsg({
          text: t("saveFailed", { error: "error" in r ? failure(r) : "" }), ok: false,
          conflict: !r.ok && r.code === "AGENT_REVISION_CONFLICT",
        });
      }
    } catch {
      setMsg({ text: t("saveFailed", { error: "" }), ok: false });
    } finally {
      setSaving(false);
    }
  }

  async function saveExclusive() {
    const name = (exEditing?.name ?? exName).trim();
    setExBusy(true);
    setExMsg(null);
    try {
      const r = await api.createAgentSkill(agentId, { name, body: exBody, expected_revision: exEditing?.file_revision });
      if (r.ok) {
        setExName(""); setExBody(""); setExEditing(null); setExShowForm(false);
        await reload();
        setExMsg({ text: t("saved"), ok: true });
        void g.reloadSkills();
      } else {
        setExMsg({ text: failure(r), ok: false, conflict: r.code === "SKILL_REVISION_CONFLICT" });
      }
    } catch {
      setExMsg({ text: t("exclusive.invalid", { error: "" }), ok: false });
    } finally {
      setExBusy(false);
    }
  }

  async function confirmDelete() {
    const name = deleteName;
    setDeleteName(null);
    if (!name) return;
    setExBusy(true);
    try {
      const r = await api.deleteAgentSkill(agentId, name, view?.exclusive.find(s => s.name === name)?.file_revision);
      if (!r.ok) {
        setExMsg({ text: failure(r), ok: false, conflict: r.code === "SKILL_REVISION_CONFLICT" });
        return;
      }
      await reload();
      void g.reloadSkills();
    } catch {
      setExMsg({ text: failure({ error: "" }), ok: false });
    } finally {
      setExBusy(false);
    }
  }

  async function openPublish(name: string) {
    setPublish({ name, preview: null as unknown as PublishPreview, overwrite: false, busy: true, error: null });
    try {
      const r = await api.previewAgentSkillPublish(agentId, name);
      if (r.ok && r.preview) setPublish({ name, preview: r.preview, overwrite: false, busy: false, error: null });
      else setPublish({ name, preview: null as unknown as PublishPreview, overwrite: false, busy: false, error: "error" in r ? failure(r) : "" });
    } catch {
      setPublish({ name, preview: null as unknown as PublishPreview, overwrite: false, busy: false, error: "" });
    }
  }

  async function confirmPublish() {
    if (!publish || publish.busy || saving || exBusy) return;
    setExBusy(true);
    setPublish({ ...publish, busy: true, error: null });
    try {
      const r = await api.publishAgentSkill(agentId, publish.name, {
        confirm: true, overwrite: publish.overwrite,
        expected_revision: view?.exclusive.find(s => s.name === publish.name)?.file_revision,
        expected_tree: publish.preview.tree.digest,
        expected_target: publish.preview.conflict?.tree_digest ?? "",
      });
      if (r.ok) {
        setPublish(null);
        await reload();
        setExMsg({ text: t("publish.success"), ok: true });
        void g.reloadSkills();
      } else if (r.error === "conflict") {
        setPublish({ ...publish, busy: false, error: "conflict" });
      } else {
        setPublish({ ...publish, busy: false, error: failure(r) });
      }
    } catch {
      setPublish({ ...publish, busy: false, error: "" });
    } finally {
      setExBusy(false);
    }
  }

  // Esc 关闭对话框（捕获阶段吃掉，避免连环关）；初始焦点在「取消」。
  useEffect(() => {
    if (!publish) return;
    cancelBtn.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setPublish(null);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      publishTrigger.current?.focus();
    };
  }, [publish !== null]); // eslint-disable-line react-hooks/exhaustive-deps

  const mode = policy?.mode ?? "inherit";
  const manual = mode === "selected" && load === "ready";
  // 动态键（来源名按 scope 取）：next-intl 的键是字面量联合类型，这里按字符串取。
  const tf = t as unknown as (key: string, values?: Record<string, unknown>) => string;
  const label = useCallback((key: string) => tf(key), [t]); // eslint-disable-line react-hooks/exhaustive-deps
  const sourceLabel = (scope: string) => `source.${scope}`;

  // ---- 行模型：按名字分组，保留同名多来源 ----
  const groups = (() => {
    if (!view) return [];
    const byName = new Map<string, AgentSkillItem[]>();
    for (const it of items) {
      if (scope && it.scope !== scope) continue;
      if (status && it.status !== status) continue;
      if (!`${it.name} ${it.description} ${it.source_id}`.toLowerCase().includes(query.trim().toLowerCase())) continue;
      const list = byName.get(it.name) ?? [];
      list.push(it);
      byName.set(it.name, list);
    }
    return [...byName.entries()].sort(([a], [b]) => a.localeCompare(b));
  })();

  const optionalGroups = groups.map(([name, items]) => [name, items.filter(i => i.status !== "exempt")] as const).filter(([, items]) => items.length);
  const builtinItems = groups.flatMap(([, items]) => items).filter((i) => i.status === "exempt");
  const hiddenCount = preview?.hiddenCount ?? Object.keys(view?.loaded.hidden ?? {}).length;
  const visibleCount = preview?.visibleCount ?? view?.loaded.visible.length ?? 0;
  const reasons: Record<string, string> = {
    agent_deny: t("reason.agent_deny"), agent_none: t("reason.agent_none"), not_selected: t("reason.not_selected"),
    missing: t("reason.missing"), version: t("reason.version"), ambiguous: t("reason.ambiguous"), cap: t("reason.cap"),
    session_minimal: t("reason.session_minimal"), session_disabled: t("reason.session_disabled"),
    platform_disabled: t("reason.platform_disabled"), shadowed: t("reason.shadowed"),
  };
  const kinds: Record<string, string> = {
    private_key: t("publish.kinds.private_key"), api_key: t("publish.kinds.api_key"),
    bearer_token: t("publish.kinds.bearer_token"), password: t("publish.kinds.password"),
    home_path: t("publish.kinds.home_path"),
  };

  function renderRow(item: AgentSkillItem, showCheck: boolean) {
    const denied = policy?.deny.includes(item.name) ?? false;
    // 「仅选中」模式下勾选态必须读**本地草稿** policy.refs，而不是服务端视图里的
    // item.selected（那是按已保存策略算的）：否则取消勾选后复选框回弹、连点两次
    // 状态错乱，保存出去的名单与用户看到的不一致。
    const bound = policy ? refBound(policy, item) : item.selected;
    const rowId = `${radios}-${item.name}-${item.scope}-${encodeURIComponent(item.source_id)}`;
    return (
      <li key={rowId} data-testid={`agent-skills-item-${item.name}-${item.scope}`}
        data-status={item.status} className="rounded-lg border border-line px-3 py-2">
        <div className="grid gap-2 sm:grid-cols-[auto_minmax(0,1fr)_auto] sm:items-start">
          <input
            id={rowId}
            type="checkbox"
            data-testid={`agent-skills-check-${item.name}-${item.scope}`}
            className="mt-1 h-4 w-4 accent-violet"
            checked={manual && showCheck ? bound : item.status === "visible" || item.status === "exempt"}
            disabled={!manual || !showCheck || saving}
            aria-describedby={`${rowId}-hint`}
            onChange={(e) => toggle(item, e.target.checked)}
          />
          <div className="min-w-0">
            <label htmlFor={rowId} className="flex flex-wrap items-center gap-2 text-sm font-medium text-txt">
              <span className="break-all">{item.name}</span>
              {preview && item.status !== "exempt" && <Badge>{ts("preview")}</Badge>}
              {item.status === "visible" && <Badge tone="ok">{t("statusVisible")}</Badge>}
              {item.status === "hidden" && <Badge tone="off">{t("statusHidden")}</Badge>}
              {item.status === "shadowed" && <Badge tone="warn">{t("statusShadowed")}</Badge>}
              {item.status === "exempt" && <Badge>{t("statusExempt")}</Badge>}
            </label>
            <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
              <Badge>{label(sourceLabel(item.scope))}</Badge>
              {item.scope !== "builtin" && item.scope !== "global" && (
                <span className="max-w-[16rem] truncate font-mono" title={item.source_id}>{item.source_id}</span>
              )}
              {item.version && <span>{t("version", { v: item.version })}</span>}
              {item.digest && <span className="font-mono" title={item.digest}>{t("digest", { d: item.digest.slice(0, 8) })}</span>}
              {item.tools.length > 0 && <span className="font-mono">{item.tools.join(", ")}</span>}
            </div>
            {item.description && <p className="mt-1 break-words text-xs text-txt">{item.description}</p>}
            <p id={`${rowId}-hint`} className="mt-1 text-[11px] text-muted">
              {!manual && t("lockNote")}
              {item.reason && <span className="text-txt"> {t("reasonLabel")}: {reasons[item.reason] ?? item.reason}</span>}
            </p>
            {item.gaps.length > 0 && (item.status === "visible" || item.status === "exempt") && (
              <p role="note" data-testid={`agent-skills-gap-${item.name}`}
                className="mt-1 rounded-md border border-amber-500/50 px-2 py-1 text-[11px] text-amber-800 night:text-amber-200">
                {t("gaps", { tools: item.gaps.join(", ") })} <span className="text-muted">{t("toolsHint")}</span>
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2 sm:justify-end">
            {mode === "inherit" && (item.status === "visible" || item.reason === "agent_deny") && (
              <button type="button" aria-pressed={denied}
                data-testid={`agent-skills-deny-${item.name}`}
                onClick={() => setDenied(item.name, !denied)}
                className="min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
                {denied ? t("deny.allow") : t("deny.turnOff")}
              </button>
            )}
          </div>
        </div>
      </li>
    );
  }

  return (
    <section aria-labelledby="agent-skills-title" data-testid="agent-skills" data-agent-id={agentId} className="min-w-0">
      <div className="flex flex-wrap items-start gap-3">
        <div className="min-w-0">
          <h3 id="agent-skills-title" className="flex items-center gap-2 text-[1rem] font-semibold text-txt">{t("title")}</h3>
          <p className="mt-0.5 text-xs text-muted">{t("subtitle")}</p>
        </div>
        <span role="status" data-testid="agent-skills-status" className="ml-auto text-xs text-muted">
          {load === "loading" && t("status.loading")}
          {load === "failed" && t("status.loadFailed")}
          {preview && load === "ready" && `${ts("preview")} · `}
          {load === "ready" && t("status.ready", { n: visibleCount })}
        </span>
      </div>

      {load === "failed" && (
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <button type="button" data-testid="agent-skills-retry" onClick={() => void reload()}
            className="min-h-8 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">
            {t("retry")}
          </button>
        </div>
      )}

      {load === "loading" && (
        <p className="mt-4 text-xs text-muted" aria-busy="true">{t("status.loading")}</p>
      )}

      {load === "ready" && policy && view && (
        <fieldset disabled={saving || exBusy} className="min-w-0">
          {/* 模式单选 */}
          <fieldset className="mt-4">
            <legend className="text-sm font-medium text-txt">{t("mode.label")}</legend>
            <div role="radiogroup" aria-label={t("mode.label")} className="mt-2 grid gap-2 sm:grid-cols-3">
              {MODES.map((m) => (
                <label key={m} className="flex cursor-pointer items-start gap-2 rounded-lg border border-line px-3 py-2 hover:bg-card2">
                  <input type="radio" name={radios} value={m} checked={mode === m} onChange={() => changeMode(m)}
                    data-testid={`agent-skills-mode-${m}`} className="mt-0.5 h-4 w-4 accent-violet" />
                  <span className="min-w-0">
                    <span className="block text-sm text-txt">{t(`mode.${m}`)}</span>
                    <span className="block text-[11px] text-muted">{t(`mode.${m}Hint`)}</span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          {/* 保存条 */}
          <div className="mt-3 flex flex-wrap items-center gap-3" data-testid="agent-skills-dirty" data-dirty={dirty ? "1" : "0"}>
            <button type="button" data-testid="agent-skills-save" onClick={() => void save()} disabled={!dirty || saving}
              className="min-h-8 rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50">
              {t("save")}
            </button>
            {dirty && <span className="text-xs text-muted">{t("unsaved")}</span>}
            {msg && (!msg.ok || !dirty) && (
              <span role={msg.ok ? "status" : "alert"} className={`text-xs ${msg.ok ? "text-txt" : "text-red-600 night:text-red-300"}`}>{msg.text}</span>
            )}
            {msg?.conflict && (
              <button type="button" className="text-xs underline" onClick={() => void reload(true)}>
                {messages.discardPolicy}
              </button>
            )}
            {hiddenCount > 0 && <span className="ml-auto text-xs text-muted">{t("hiddenCount", { n: hiddenCount })}</span>}
          </div>

          <div className="mt-4 flex flex-wrap gap-2">
            <input type="search" className="field min-w-0 flex-[1_1_155px]" aria-label={ts("findSkill")} placeholder={ts("findSkill")} value={query} onChange={e => setQuery(e.target.value)} />
            <select className="field !w-auto" aria-label={ts("sources")} value={scope} onChange={e => setScope(e.target.value)}>
              <option value="">{ts("sources")}</option>
              {[...new Set(view.items.map(item => item.scope))].map(key => <option key={key} value={key}>{label(sourceLabel(key))}</option>)}
            </select>
            <select className="field !w-auto" aria-label={ts("statuses")} value={status} onChange={e => setStatus(e.target.value)}>
              <option value="">{ts("statuses")}</option><option value="visible">{t("statusVisible")}</option>
              <option value="hidden">{t("statusHidden")}</option><option value="shadowed">{t("statusShadowed")}</option>
              <option value="exempt">{t("builtin")}</option>
            </select>
          </div>
          {/* 豁免内置（单列） */}
          <section aria-labelledby={secBuiltin} className="mt-5">
            <h4 id={secBuiltin} className="text-sm font-medium text-txt">{t("builtin")}</h4>
            <p className="text-[11px] text-muted">{t("builtinHint")}</p>
            <ul className="mt-2 space-y-2">{builtinItems.map((it) => renderRow(it, false))}</ul>
          </section>

          {/* 可选技能 */}
          <section aria-labelledby={secOptional} className="mt-5">
            <h4 id={secOptional} className="text-sm font-medium text-txt">{t("optional")}</h4>
            {optionalGroups.length === 0 ? (
              <p className="mt-2 rounded-lg border border-dashed border-line px-3 py-4 text-xs text-muted">{t("empty.available")}</p>
            ) : mode === "none" ? (
              <p className="mt-2 text-xs text-muted">{t("empty.none")}</p>
            ) : mode === "selected" && policy.refs.length === 0 ? (
              <p className="mt-2 text-xs text-muted" data-testid="agent-skills-empty-selected">{t("empty.selected")}</p>
            ) : null}
            <ul className="mt-2 space-y-2">
              {optionalGroups.map(([name, items]) => {
                const rows = mode === "selected" || status || scope || query.trim() ? items : items.filter((i) => i.status !== "shadowed");
                const shadowed = mode === "selected" || status || scope || query.trim() ? [] : items.filter((i) => i.status === "shadowed");
                return (
                  <li key={name} className="space-y-2">
                    <ul className="space-y-2">{rows.map((it) => renderRow(it, true))}</ul>
                    {shadowed.length > 0 && (
                      <p className="px-3 text-[11px] text-muted">
                        {t("sameName", { list: shadowed.map((s) => `${label(sourceLabel(s.scope))}${s.scope === "project" || s.scope === "session" ? `(${s.source_id})` : ""}`).join(" · ") })}
                      </p>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>

          {/* 需要重绑 */}
          {staleRefs.length > 0 && (
            <section aria-labelledby={secStale} data-testid="agent-skills-stale" className="mt-5 rounded-lg border border-amber-500/50 p-3">
              <h4 id={secStale} className="text-sm font-medium text-amber-800 night:text-amber-200">{t("stale.title")}</h4>
              <p className="text-[11px] text-muted">{t("stale.hint")}</p>
              <ul className="mt-2 space-y-2">
                {staleRefs.map((s, idx) => {
                  const candidates = view.items.filter((i) => i.name === s.name && i.status !== "exempt");
                  return (
                    <li key={`${s.name}-${idx}`} data-testid={`agent-skills-stale-${s.name}`} className="text-xs text-txt">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">{s.name}</span>
                        <Badge tone="warn">{label(sourceLabel(s.scope))}</Badge>
                        <span className="font-mono text-muted">{s.source_id || "—"}</span>
                        <span>{reasons[s.current ? "version" : "missing"]}</span>
                        {s.current && <span className="font-mono">{t("version", { v: s.current })}</span>}
                      </div>
                      {s.elsewhere && <p className="mt-1 text-[11px] text-muted">{t("stale.elsewhere", { list: s.elsewhere })}</p>}
                      <div className="mt-1 flex flex-wrap gap-2">
                        {candidates.map((c) => (
                          <button key={`${c.scope}-${c.source_id}`} type="button"
                            data-testid={`agent-skills-rebind-${s.name}-${c.scope}`}
                            onClick={() => rebind(s, { scope: c.scope, source_id: c.source_id })}
                            className="min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2">
                            {t("stale.rebind", { source: `${label(sourceLabel(c.scope))}${c.scope === "project" || c.scope === "session" ? `(${c.source_id})` : ""}` })}
                          </button>
                        ))}
                        <button type="button" data-testid={`agent-skills-remove-ref-${s.name}`} onClick={() => removeRef(s.name)}
                          className="min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2">
                          {t("stale.remove")}
                        </button>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </section>
          )}

          {/* 专属技能 */}
          <section aria-labelledby={secEx} data-testid="agent-skills-exclusive" className="mt-5">
            <div className="flex flex-wrap items-center gap-3">
              <h4 id={secEx} className="text-sm font-medium text-txt">{t("exclusive.title")}</h4>
              <button type="button" disabled={editing} data-testid="agent-skills-new" onClick={() => { setExShowForm(true); setExEditing(null); setExName(""); setExBody(t("exclusive.template")); setExMsg(null); }}
                className="ml-auto min-h-8 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">
                {t("exclusive.new")}
              </button>
            </div>
            <p className="text-[11px] text-muted">{t("exclusive.hint")}</p>
            {view.exclusive.length === 0 ? (
              <p className="mt-2 text-xs text-muted">{t("exclusive.empty")}</p>
            ) : (
              <ul className="mt-2 space-y-2">
                {view.exclusive.map((s) => (
                  <li key={s.name} data-testid={`agent-skills-exclusive-${s.name}`} className="flex flex-wrap items-center gap-2 rounded-lg border border-line px-3 py-2">
                    <div className="min-w-0 flex-1">
                      <span className="break-all text-sm font-medium text-txt">{s.name}</span>
                      <Badge>{label("source.agent")}</Badge>
                      {s.version && <span className="text-[11px] text-muted">{t("version", { v: s.version })}</span>}
                      {s.description && <p className="text-xs text-muted">{s.description}</p>}
                    </div>
                    <button type="button" disabled={editing} onClick={() => { setExShowForm(true); setExEditing(s); setExName(s.name); setExBody(s.raw); setExMsg(null); }}
                      className="min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2">{t("exclusive.edit")}</button>
                    <button type="button" data-testid={`agent-skills-publish-${s.name}`} ref={(el) => { if (el) publishTrigger.current = el; }}
                      onClick={() => void openPublish(s.name)}
                      className="min-h-8 rounded-md border border-line2 px-2 text-xs text-txt hover:bg-card2">{t("publish.action")}</button>
                    <button type="button" disabled={exEditing?.name === s.name} onClick={() => setDeleteName(s.name)} aria-label={`${t("exclusive.delete")} ${s.name}`}
                      className="min-h-8 rounded-md border border-line2 px-2 text-xs text-red-600 hover:bg-card2 night:text-red-300">{t("exclusive.delete")}</button>
                    {s.integrity && ["changed", "pending"].includes(s.integrity.status) && (
                      <div className="w-full">
                        <ConfirmPanel key={s.integrity.digest} name={s.name} scripts={s.integrity.install_scripts ?? []}
                          scan={s.integrity.scan} busy={exBusy} onConfirm={async approved => {
                            setExBusy(true);
                            try {
                              const r = await confirmSkill(s.name, approved, { scope: "agent", agent_id: agentId, expected_digest: s.integrity?.digest });
                              if (!r.ok) { setExMsg({ text: failure({ error: r.error || "" }), ok: false }); return; }
                              await reload();
                              setExMsg({ text: t("saved"), ok: true });
                            } catch { setExMsg({ text: failure({ error: "" }), ok: false }); }
                            finally { setExBusy(false); }
                          }} />
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {exMsg && (!exShowForm || exMsg.ok) && <p role={exMsg.ok ? "status" : "alert"} className={`mt-2 text-xs ${exMsg.ok ? "text-txt" : "text-red-600 night:text-red-300"}`}>{exMsg.text}</p>}

            {exMsg?.conflict && (
              <button type="button" className="text-xs underline" onClick={() => {
                setExShowForm(false); setExEditing(null); setExMsg(null); void reload();
              }}>
                {messages.discardSkill}
              </button>
            )}
            {exShowForm && (
              <form className="mt-3 space-y-2 rounded-lg border border-line p-3" data-testid="agent-skills-exclusive-form"
                onSubmit={(e) => { e.preventDefault(); void saveExclusive(); }}>
                <label className="block text-xs text-txt">
                  {t("exclusive.name")}
                  <input value={exEditing?.name ?? exName} onChange={(e) => setExName(e.target.value)} disabled={exEditing !== null}
                    readOnly={exEditing !== null} required pattern="[a-z0-9][a-z0-9_-]{0,63}"
                    data-testid="agent-skills-exclusive-name"
                    className="mt-1 w-full rounded-md border border-line2 bg-card px-2 py-1 font-mono text-xs text-txt" />
                </label>
                <label className="block text-xs text-txt">
                  {t("exclusive.body")}
                  <textarea value={exBody.replaceAll("\r\n", "\n")} onChange={(e) => setExBody(restoreNewlines(exEditing?.raw ?? "", e.target.value))} rows={10} required
                    data-testid="agent-skills-exclusive-body" spellCheck={false}
                    className="mt-1 w-full rounded-md border border-line2 bg-card px-2 py-1 font-mono text-xs text-txt" />
                </label>
                {exMsg && !exMsg.ok && <p role="alert" className="text-xs text-red-600 night:text-red-300">{exMsg.text}</p>}
                <div className="flex flex-wrap gap-2">
                  <button type="submit" disabled={exBusy || !(exEditing?.name ?? exName).trim() || !exBody.trim()}
                    data-testid="agent-skills-exclusive-save"
                    className="min-h-8 rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50">
                    {t("exclusive.save")}
                  </button>
                  <button type="button" onClick={() => { setExShowForm(false); setExEditing(null); setExMsg(null); }}
                    className="min-h-8 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">{t("exclusive.cancel")}</button>
                </div>
              </form>
            )}
          </section>
        </fieldset>
      )}

      {/* 删除确认 */}
      {deleteName && (
        <div role="dialog" aria-modal="true" aria-label={t("exclusive.deleteTitle")} data-testid="agent-skills-delete-dialog"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4">
          <div className="w-full max-w-md rounded-xl border border-line bg-card p-4">
            <h3 className="text-sm font-semibold text-txt">{t("exclusive.deleteTitle")}</h3>
            <p className="mt-2 text-xs text-txt">{t("exclusive.deleteMsg", { name: deleteName })}</p>
            <div className="mt-3 flex justify-end gap-2">
              <button type="button" autoFocus onClick={() => setDeleteName(null)}
                className="min-h-8 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">{t("exclusive.cancel")}</button>
              <button type="button" disabled={saving || exBusy} onClick={() => void confirmDelete()}
                className="min-h-8 rounded-lg bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:opacity-90">{t("exclusive.delete")}</button>
            </div>
          </div>
        </div>
      )}

      {/* 发布预览 / 确认 */}
      {publish && (
        <div role="dialog" aria-modal="true" aria-labelledby="agent-skills-publish-title" data-testid="agent-skills-publish-dialog"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4">
          <div className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border border-line bg-card p-4">
            <h3 id="agent-skills-publish-title" className="text-sm font-semibold text-txt">{t("publish.title")}</h3>
            {publish.busy && !publish.preview ? (
              <p className="mt-2 text-xs text-muted" aria-busy="true">{t("status.loading")}</p>
            ) : !publish.preview ? (
              <p role="alert" className="mt-2 text-xs text-red-600 night:text-red-300">{t("publish.failed", { error: publish.error ?? "" })}</p>
            ) : (
              <div className="mt-3 space-y-3 text-xs text-txt">
                <dl className="grid gap-2 sm:grid-cols-2">
                  <div className="rounded-lg border border-line p-2">
                    <dt className="text-muted">{t("publish.sourceLabel")}</dt>
                    <dd className="mt-1 break-all font-medium">{publish.preview.source.name} <Badge>{t("publish.originExclusive")}</Badge></dd>
                    <dd className="mt-1 font-mono text-[11px] text-muted">{t("digest", { d: publish.preview.source.digest.slice(0, 8) })}</dd>
                  </div>
                  <div className="rounded-lg border border-line p-2">
                    <dt className="text-muted">{t("publish.targetLabel")}</dt>
                    <dd className="mt-1 break-all font-medium">{publish.preview.target.name} <Badge>{t("publish.originPublic")}</Badge></dd>
                    <dd className="mt-1 font-mono text-[11px] text-muted">{publish.preview.target.path}</dd>
                    <dd className="mt-1 text-[11px] text-muted">{t("publish.files", { n: publish.preview.tree.file_count })}</dd>
                  </div>
                </dl>

                {publish.preview.conflict && (
                  <p role="alert" data-testid="agent-skills-publish-conflict" className="rounded-md border border-amber-500/50 px-2 py-1 text-amber-800 night:text-amber-200">
                    {t("publish.conflict")} <span className="font-mono">{publish.preview.conflict.name}</span>
                  </p>
                )}
                {publish.preview.sensitive.length > 0 ? (
                  <div role="note" data-testid="agent-skills-publish-sensitive" className="rounded-md border border-red-500/40 px-2 py-1 text-red-700 night:text-red-300">
                    <p className="font-medium">{t("publish.sensitive")}</p>
                    <ul className="mt-1 max-h-32 space-y-0.5 overflow-y-auto font-mono text-[11px]">
                      {publish.preview.sensitive.map((f, i) => (
                        <li key={i}>{kinds[f.kind] ?? f.kind} · {f.file}:{f.line}</li>
                      ))}
                    </ul>
                  </div>
                ) : (
                  <p className="text-muted">{t("publish.sensitiveNone")}</p>
                )}
                <p className="text-muted">{t("publish.affected", { names: publish.preview.affected_agents.map((a) => a.name).join(" · ") || "—" })}</p>

                {publish.preview.conflict && (
                  <label className="flex items-center gap-2">
                    <input type="checkbox" checked={publish.overwrite} disabled={publish.busy}
                      data-testid="agent-skills-publish-overwrite"
                      onChange={(e) => setPublish({ ...publish, overwrite: e.target.checked })} className="h-4 w-4 accent-violet" />
                    <span>{t("publish.overwrite")}</span>
                  </label>
                )}
                {publish.error === "conflict" && (
                  <p role="alert" data-testid="agent-skills-publish-error" className="text-red-600 night:text-red-300">{t("publish.conflictError")}</p>
                )}
                {publish.error && publish.error !== "conflict" && (
                  <p role="alert" className="text-red-600 night:text-red-300">{t("publish.failed", { error: publish.error })}</p>
                )}
              </div>
            )}
            <div className="mt-4 flex flex-wrap justify-end gap-2">
              <button ref={cancelBtn} type="button" data-testid="agent-skills-publish-cancel" onClick={() => setPublish(null)}
                className="min-h-8 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">{t("publish.cancel")}</button>
              <button type="button" data-testid="agent-skills-publish-confirm" disabled={!publish.preview || publish.busy || saving || exBusy}
                onClick={() => void confirmPublish()}
                className="min-h-8 rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50">
                {t("publish.confirm")}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
