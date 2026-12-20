"use client";

// AgentDetail — 目录右栏：固定头部（头像、名称、简介、开始对话、更多）+ 七个页签
// （概览 / 身份与模型 / 工具与权限 / 技能 / 记忆 / 本能 / 子智能体）。
// 受控展示组件：草稿、保存、脏标记都在 AgentsSettings 里；这里只负责页签切换
// （role=tablist + 方向键）与归档只读态。窄屏由父组件做目录 ↔ 详情逐级返回。

import { useId, useRef, type KeyboardEvent } from "react";
import { useTranslations } from "next-intl";
import { AgentIcon } from "@/components/icons";
import { agentHex } from "@/lib/theme";
import type { SubagentTypeInfo } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import type { IdentityDraft } from "@/lib/agents/agentDirectory";
import { AgentOverviewTab, type DetailTab } from "./AgentOverviewTab";
import { AgentIdentityTab } from "./AgentIdentityTab";
import { AgentToolsTab } from "./AgentToolsTab";
import { SubagentsTab, type SubagentTabState } from "./AgentSubagentsTab";
import type { AgentDetailPanel } from "./panels";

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
  archived,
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
}) {
  const t = useTranslations("settings.agents.dir");
  const tt = useTranslations("settings.agents.dir.tabs");
  const uid = useId();
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const hex = agentHex(agent.color);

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
    <div className="flex min-h-0 flex-col" data-agent-detail={agent.id} data-agent-archived={archived ? "true" : "false"}>
      <header className="sticky top-0 z-10 border-b border-line bg-base px-[var(--ui-page-pad,24px)] pb-[var(--ui-panel-pad)] pt-[var(--ui-panel-pad)]">
        <div className="flex min-h-[var(--ui-control-h)] items-center gap-3">
          <span aria-hidden className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg" style={{ background: hex + "22", color: hex }}>
            <AgentIcon name={agent.icon} className="h-5 w-5" />
          </span>
          <div className="min-w-0 flex-1">
            <h2 className="truncate text-base font-semibold text-txt" title={agent.name}>{agent.name}</h2>
            <p className="truncate text-xs text-faint" title={agent.description || ""}>
              {agent.description || t("overview.noDuties")} · @{agent.id}
            </p>
          </div>
          {agent.is_default && <span className="rounded-full border border-violet/40 bg-violet/10 px-1.5 py-px text-[10px] text-violet">{t("defaultBadge")}</span>}
          {archived && <span className="rounded-full border border-line px-1.5 py-px text-[10px] text-muted">{t("archivedBadge")}</span>}
          <button type="button" disabled={archived} onClick={onStartChat} className="min-h-[var(--ui-control-h)] whitespace-nowrap rounded-lg bg-violet max-sm:whitespace-normal px-4 text-[var(--ui-font)] font-medium text-white hover:opacity-90 disabled:opacity-50">
            {t("startChat")}
          </button>
          <div className="relative flex items-center gap-1">
            {!archived && !agent.is_default && (
              <button type="button" onClick={onSetDefault} className="min-h-[var(--ui-action-h)] whitespace-nowrap rounded-lg border border-line px-3 text-xs max-sm:whitespace-normal text-txt hover:border-violet/30">{t("setDefault")}</button>
            )}
            {!archived && (
              <button type="button" onClick={onClone} className="min-h-[var(--ui-action-h)] whitespace-nowrap rounded-lg border border-line px-3 text-xs max-sm:whitespace-normal text-txt hover:border-violet/30">{t("clone")}</button>
            )}
            {archived ? (
              <button type="button" onClick={onRestore} className="min-h-[var(--ui-action-h)] whitespace-nowrap rounded-lg border border-line px-3 text-xs max-sm:whitespace-normal text-txt hover:border-violet/30">{t("restore")}</button>
            ) : (
              <button type="button" onClick={onArchive} aria-label={`${t("archive")} ${agent.name}`} className="min-h-[var(--ui-action-h)] whitespace-nowrap rounded-lg border border-line px-3 text-xs max-sm:whitespace-normal text-red hover:border-red/40">{t("archive")}</button>
            )}
          </div>
        </div>

        <div role="tablist" aria-label={agent.name} className="mt-1 -mb-[var(--ui-panel-pad)] flex gap-1 overflow-x-auto">
          {DETAIL_TABS.map((id, i) => {
            const label = tt(id);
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
                className={`min-h-[var(--ui-control-h)] shrink-0 whitespace-nowrap border-b-2 px-3 text-[var(--ui-font)] outline-none focus-visible:ring-2 focus-visible:ring-violet/60 ${
                  selected ? "border-violet text-violet" : "border-transparent text-muted hover:text-txt"
                }`}
              >
                {label}
                {id === "subagents" && Object.keys(agent.subagent_models ?? {}).length > 0 && (
                  <span className="ml-1 text-[10px] text-faint">({Object.keys(agent.subagent_models ?? {}).length})</span>
                )}
              </button>
            );
          })}
        </div>
      </header>

      <div className="min-h-0 flex-1 px-[var(--ui-page-pad,24px)] py-[var(--ui-panel-pad)]" id={`${uid}-panel-${tab}`} role="tabpanel" aria-labelledby={`${uid}-tab-${tab}`}>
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
            subTypes={subTypes}
            onSubTypeUpdated={onSubTypeUpdated}
          />
        )}
        {tab === "skills" && (
          <div data-agent-panel-slot="skills"><SkillsPanel agentId={agent.id} /></div>
        )}
        {tab === "memory" && (
          <div data-agent-panel-slot="memory"><MemoryPanel agentId={agent.id} /></div>
        )}
        {tab === "instincts" && (
          <div data-agent-panel-slot="instincts"><InstinctsPanel agentId={agent.id} /></div>
        )}
        {tab === "subagents" && (
          <SubagentsTab agent={agent} state={sub} readOnly={archived} onState={onSub} feedback={feedback} />
        )}
      </div>

      {editable && (dirty || busy || feedback) && (
        <footer data-agent-save-bar className="sticky bottom-0 z-10 flex min-h-[var(--ui-save-h,48px)] items-center gap-3 border-t border-line bg-card px-[var(--ui-page-pad,24px)] py-1" role="region" aria-label="save">
          {/* P10-02：错误优先于「未保存」——离线保存失败时草稿仍是脏的，错误不能被
              dirty 文案盖掉（否则用户分不清失败与未保存，更不能显示成功）。 */}
          <span
            className={`text-xs ${feedback?.ok && !(dirty && !feedback?.ok) ? "text-violet" : "text-red"}`}
            role={feedback && !feedback.ok ? "alert" : "status"}
            aria-live="polite"
            data-agent-feedback={feedback && !feedback.ok ? "error" : busy ? "busy" : dirty ? "dirty" : feedback?.ok ? "ok" : undefined}
          >
            {busy ? "…" : feedback && !feedback.ok ? feedback.text : dirty ? t("identity.dirty") : feedback?.text ?? ""}
          </span>
          <div className="ml-auto flex gap-2">
            <button type="button" onClick={onDiscard} disabled={busy || !dirty} className="min-h-[var(--ui-control-h)] rounded-lg border border-line px-4 text-[var(--ui-font)] text-txt disabled:opacity-50">
              {t("identity.discard")}
            </button>
            <button type="button" onClick={onSave} disabled={busy || !dirty} data-agent-save className="min-h-[var(--ui-control-h)] rounded-lg bg-violet px-4 text-[var(--ui-font)] font-medium text-white disabled:opacity-50">
              {busy ? "…" : t("identity.save")}
            </button>
          </div>
        </footer>
      )}
    </div>
  );
}
