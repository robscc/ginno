"use client";

// AgentDetail — 目录右栏：固定头部（头像、名称、简介、开始对话、更多）+ 七个页签
// （概览 / 身份与模型 / 工具与权限 / 技能 / 记忆 / 本能 / 子智能体）。
// 受控展示组件：草稿、保存、脏标记都在 AgentsSettings 里；这里只负责页签切换
// （role=tablist + 方向键）与归档只读态。窄屏由父组件做目录 ↔ 详情逐级返回。

import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { useTranslations } from "next-intl";
import { BookOpen, Brain, ChevronLeft, Ellipsis, LayoutGrid, Network, Puzzle, UserRound, Wrench } from "lucide-react";
import { IconDesigner } from "./IconDesigner";
import { SubagentTypesEditor } from "./SubagentTypesEditor";

import type { SubagentTypeInfo } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import type { IdentityDraft } from "@/lib/agents/agentDirectory";
import { AgentOverviewTab, type DetailTab } from "./AgentOverviewTab";
import { AgentIdentityTab } from "./AgentIdentityTab";
import { AgentToolsTab } from "./AgentToolsTab";
import { SubagentsTab, type SubagentTabState } from "./AgentSubagentsTab";
import type { AgentDetailPanel } from "./panels";

const tabIcons = { overview: LayoutGrid, identity: UserRound, tools: Wrench, skills: Puzzle, memory: BookOpen, instincts: Brain, subagents: Network };
export const DETAIL_TABS: DetailTab[] = ["overview", "identity", "tools", "skills", "memory", "instincts", "subagents"];

export function AgentDetail({
  agent,
  tab,
  onTab,
  identity,
  onIdentity,
  tools,
  onTools,
  deny,
  onDeny,
  sub,
  onSub,
  dirty,
  busy,
  feedback,
  skillsPanel,
  memoryPanel,
  instinctsPanel,
  subTypes,
  onSubTypeUpdated,
  onSave,
  onDiscard,
  onStartChat,
  onOpenHome,
  onOpenSession,
  onSetDefault,
  onClone,
  onArchive,
  onRestore,
  archived, onBack, panelDirty, onPanelDirtyChange, onLeave, onAgentSaved,
}: {
  agent: AgentConfig;
  tab: DetailTab;
  onTab: (t: DetailTab) => void;
  identity: IdentityDraft;
  onIdentity: (patch: Partial<IdentityDraft>) => void;
  tools: string[];
  onTools: (next: string[]) => void;
  deny: string[];
  onDeny: (next: string[]) => void;
  sub: SubagentTabState;
  onSub: (next: SubagentTabState) => void;
  dirty: boolean;
  busy: boolean;
  feedback: { text: string; ok: boolean } | null;
  /** ⚠️ 集成点：技能 / 记忆 / 本能分支提供真实实现（默认导出 {agentId}）。 */
  skillsPanel: AgentDetailPanel;
  memoryPanel: AgentDetailPanel;
  instinctsPanel: AgentDetailPanel;
  subTypes: SubagentTypeInfo[];
  onSubTypeUpdated: (ty: SubagentTypeInfo) => void;
  onSave: () => void;
  onDiscard: () => void;
  onStartChat: () => void;
  onOpenHome: () => void;
  onOpenSession: (id: string) => void;
  onSetDefault: () => void;
  onClone: () => void;
  onArchive: () => void;
  onRestore: () => void;
  archived: boolean;
  onBack?: () => void;
  panelDirty?: boolean;
  /** Independent panels (including memory) report unsaved edits here and clear on save/cancel. */
  onPanelDirtyChange?: (dirty: boolean) => void;
  onAgentSaved?: (agentId: string) => void;
  onLeave?: (action: () => void) => void;
}) {
  const t = useTranslations("settings.agents.dir");
  const tt = useTranslations("settings.agents.dir.tabs");
  const uid = useId();
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const ts = useTranslations("settings.agents.studio");
  const [more, setMore] = useState(false);
  const moreButton = useRef<HTMLButtonElement>(null);
  const actions = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!more) return;
    function outside(e: PointerEvent) {
      if (!actions.current?.contains(e.target as Node)) setMore(false);
    }
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [more]);
  const valid = !!identity.name.trim();
  const onTabKey = (e: KeyboardEvent, i: number) => {
    let next: number | null = null;
    if (e.key === "ArrowRight") next = (i + 1) % DETAIL_TABS.length;
    else if (e.key === "ArrowLeft") next = (i - 1 + DETAIL_TABS.length) % DETAIL_TABS.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = DETAIL_TABS.length - 1;
    if (next === null) return;
    e.preventDefault();
    const id = DETAIL_TABS[next];
    onTab(id);
    tabRefs.current[id]?.focus();
  };

  const editable = !archived;
  const SkillsPanel = skillsPanel;
  const MemoryPanel = memoryPanel;
  const InstinctsPanel = instinctsPanel;

  return (
    <div className="flex min-h-0 flex-1 flex-col" data-agent-detail={agent.id} data-agent-archived={archived ? "true" : "false"}>
      <header className="relative z-10 shrink-0 border-b border-line bg-card px-[var(--ui-page-pad)] pt-[var(--ui-panel-pad)]">
        <div className="flex flex-wrap items-center gap-3">
          {onBack && <button type="button" data-agent-back-to-directory aria-label={t("directoryLabel")} onClick={onBack} className="studioBack min-h-ui-action min-w-ui-action place-items-center rounded-lg text-muted hover:bg-card2"><ChevronLeft size={18} /></button>}
          <IconDesigner hero disabled={archived} icon={identity.icon || "duck"} color={identity.color || "indigo"} onChange={onIdentity} />
          <div className="min-w-0 flex-[1_1_120px]">
            <div className="flex items-center gap-2">
              <h2 className="truncate text-[1rem] font-semibold text-txt" title={identity.name}>{identity.name || agent.id}</h2>
              {(agent.is_default || archived) && <span className="shrink-0 rounded-full bg-violet/10 px-2 py-0.5 text-[11px] text-violet">{t(archived ? "archivedBadge" : "defaultBadge")}</span>}
            </div>
            <p className="truncate text-xs text-faint" title={identity.description}>@{agent.id} · {identity.description || t("overview.noDuties")}</p>
          </div>
          <div className="ml-auto flex items-center gap-2">
            <button type="button" disabled={archived || busy} onClick={onStartChat} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-3 text-xs text-txt hover:border-violet/40">
              {t("startChat")}
            </button>
            {archived && <button type="button" disabled={busy} className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-3 text-xs text-white" onClick={onRestore}>{t("restore")}</button>}
            {!archived && <div ref={actions} className="relative" onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) setMore(false); }}
              onKeyDown={e => { if (e.key === "Escape" && more) { e.stopPropagation(); setMore(false); moreButton.current?.focus(); } }}>
              <button ref={moreButton} type="button" aria-label={t("more")} aria-expanded={more} onClick={() => { moreButton.current?.focus(); setMore(!more); }} className="grid min-h-[var(--ui-action-h)] min-w-ui-action w-8 place-items-center rounded-lg border border-line text-muted"><Ellipsis size={16} /></button>
              {more && <div className="absolute right-0 top-full z-20 mt-1 grid min-w-36 rounded-xl border border-line bg-card p-1 text-xs text-txt shadow-lg"
                onMouseDown={e => e.preventDefault()} onClick={() => setMore(false)}>
                {!agent.is_default && <button type="button" className="rounded-lg p-2 text-left hover:bg-card2" onClick={onSetDefault}>{t("setDefault")}</button>}
                <button type="button" className="rounded-lg p-2 text-left hover:bg-card2" onClick={onClone}>{t("clone")}</button>
                <button type="button" aria-label={`${t("archive")} ${agent.name}`} className="rounded-lg p-2 text-left text-red hover:bg-card2" onClick={onArchive}>{t("archive")}</button>
              </div>}
            </div>}
          </div>
        </div>

        <div role="tablist" aria-label={agent.name} className="mt-3 flex gap-1 overflow-x-auto">
          {DETAIL_TABS.map((id, i) => {
            const label = tt(id);
            const Glyph = tabIcons[id];
            const selected = id === tab;
            return (
              <button
                key={id}
                ref={(el) => {
                  tabRefs.current[id] = el;
                }}
                role="tab"
                type="button"
                id={`${uid}-tab-${id}`}
                aria-selected={selected}
                aria-controls={`${uid}-panel-${id}`}
                tabIndex={selected ? 0 : -1}
                onKeyDown={(e) => onTabKey(e, i)}
                onClick={() => onTab(id)}
                className={`flex items-center gap-1.5 min-h-[var(--ui-control-h)] shrink-0 whitespace-nowrap border-b-2 px-2 text-[13px] outline-none focus-visible:ring-2 focus-visible:ring-violet/60 ${
                  selected ? "border-violet text-violet" : "border-transparent text-muted hover:text-txt"
                }`}
              >
                <Glyph size={14} aria-hidden />{label}
                {id === "subagents" && Object.keys(agent.subagent_models ?? {}).length > 0 && (
                  <span className="ml-1 text-[10px] text-faint">({Object.keys(agent.subagent_models ?? {}).length})</span>
                )}
              </button>
            );
          })}
        </div>
      </header>

      <div key={tab} className="min-h-0 flex-1 overflow-y-auto [overflow-wrap:anywhere] px-[var(--ui-page-pad,24px)] py-[var(--ui-panel-pad)]" id={`${uid}-panel-${tab}`} role="tabpanel" aria-labelledby={`${uid}-tab-${tab}`}>
        {archived && <p className="mb-3 text-xs text-muted" role="status">{t("readOnly")}</p>}
        {tab === "overview" && <AgentOverviewTab agent={agent} onTab={onTab} onOpenHome={onOpenHome} onOpenSession={onOpenSession} />}
        {tab === "identity" && <AgentIdentityTab agent={agent} draft={identity} readOnly={archived} onChange={onIdentity} />}
        {tab === "tools" && (
          <AgentToolsTab
            agent={agent}
            tools={tools}
            connectorsDeny={deny}
            readOnly={archived}
            onTools={onTools}
            onDeny={onDeny}
            onDirtyChange={onPanelDirtyChange}
            onLeave={onLeave}
            subTypes={subTypes}
            onSubTypeUpdated={onSubTypeUpdated}
          />
        )}
        <fieldset className="min-w-0" disabled={archived && tab !== "memory"}>
        {tab === "skills" && (
          <div data-agent-panel-slot="skills"><SkillsPanel agentId={agent.id} onAgentSaved={onAgentSaved} onDirtyChange={onPanelDirtyChange} /></div>
        )}
        {tab === "memory" && (
          <div data-agent-panel-slot="memory"><MemoryPanel agentId={agent.id} readOnly={archived} onLeave={onLeave} onAgentSaved={onAgentSaved} onDirtyChange={onPanelDirtyChange} /></div>
        )}
        {tab === "instincts" && (
          <div data-agent-panel-slot="instincts"><InstinctsPanel agentId={agent.id} readOnly={archived} onAgentSaved={onAgentSaved} /></div>
        )}
        </fieldset>
        {tab === "subagents" && (
          <>
          <SubagentsTab catalog={subTypes} agent={agent} state={sub} readOnly={archived} onState={onSub} feedback={feedback} />
          <fieldset disabled={archived} className="mt-4 min-w-0 rounded-xl border border-line p-3">
            <details><summary className="cursor-pointer text-sm font-medium text-txt">{t("tools.globalTypes")}</summary>
              <p className="my-2 text-xs text-muted">{t("tools.globalTypesNote")}</p>
              <SubagentTypesEditor subTypes={subTypes} onUpdated={onSubTypeUpdated} onDirtyChange={onPanelDirtyChange} />
            </details>
          </fieldset></>
        )}
      </div>

      {editable && (
        <footer data-agent-save-bar className="shrink-0 flex flex-wrap min-h-[var(--ui-save-h,48px)] items-center gap-3 border-t border-line bg-card px-[var(--ui-page-pad,24px)] py-1" role="region" aria-label={t("identity.save")}>
          {/* P10-02：错误优先于「未保存」——离线保存失败时草稿仍是脏的，错误不能被
              dirty 文案盖掉（否则用户分不清失败与未保存，更不能显示成功）。 */}
          <span
            className={`min-w-0 flex-1 break-words text-xs ${feedback && !feedback.ok || !valid ? "text-red" : dirty || panelDirty ? "text-violet" : "text-muted"}`}
            role={feedback && !feedback.ok ? "alert" : "status"}
            aria-live="polite"
            data-agent-feedback={feedback && !feedback.ok ? "error" : busy ? "busy" : dirty || panelDirty ? "dirty" : feedback?.ok ? "ok" : undefined}
          >
            {busy ? "…" : feedback && !feedback.ok ? feedback.text : !valid ? ts("required") : panelDirty ? ts("panelDirty") : dirty ? t("identity.dirty") : feedback?.text ?? ts("saved")}
          </span>
          <div className="ml-auto flex gap-2">
            <button type="button" onClick={onDiscard} disabled={busy || !dirty} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt disabled:opacity-50">
              {t("identity.discard")}
            </button>
            <button type="button" onClick={onSave} disabled={busy || !dirty || !valid} data-agent-save className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-4 text-[var(--ui-font)] font-medium text-white disabled:opacity-50">
              {busy ? "…" : t("identity.save")}
            </button>
          </div>
        </footer>
      )}
    </div>
  );
}
