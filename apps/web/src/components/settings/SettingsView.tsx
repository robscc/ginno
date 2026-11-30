"use client";

import { useRef } from "react";
import { useTranslations } from "next-intl";
import { SettingsNav } from "./SettingsNav";
import { SettingsTabs } from "./SettingsTabs";
import { defaultTab, getGroup, isValidSub } from "./settingsGroups";
import { VoiceSettings } from "./VoiceSettings";
import { ModelApiSettings } from "./ModelApiSettings";
import { SkillsSettings } from "./SkillsSettings";
import { McpSettings } from "./McpSettings";
import { AgentsSettings } from "./AgentsSettings";
import { MemorySettings } from "./MemorySettings";
import { InstinctsSettings } from "./InstinctsSettings";
import { WorkflowsSettings } from "./WorkflowsSettings";
import { GeneralSettings } from "./GeneralSettings";
import { ExperimentalSettings } from "./ExperimentalSettings";
import { NotificationsSettings } from "./NotificationsSettings";
import { FloatingSettings } from "./FloatingSettings";
import { KnowledgeSettings } from "./KnowledgeSettings";
import { ContextFoldersSettings } from "./ContextFoldersSettings";
import { WebSearchSettings } from "./WebSearchSettings";
import { ExternalAgentsSettings } from "./ExternalAgentsSettings";
import { PermissionsSettings } from "./PermissionsSettings";
import { HooksSettings } from "./HooksSettings";
import { EnvVarsSettings } from "./EnvVarsSettings";
import { SessionFilesSettings } from "./SessionFilesSettings";
import { UsageSettings } from "./UsageSettings";
import { ToolLabelsSettings } from "./ToolLabelsSettings";
import { SynthesisQualitySettings } from "./SynthesisQualitySettings";
import { DiagnosticsSettings } from "./DiagnosticsSettings";
import { SettingsCorruptBanner } from "./SettingsCorruptBanner";

// 按 (group, sub) 渲染对应面板；sub 缺省取分组默认 tab，非法 sub 走 unknownTab 兜底。
function TabPanel({ tab }: { tab: string }) {
  switch (tab) {
    case "voice":
      return <VoiceSettings />;
    case "model-api":
      return <ModelApiSettings />;
    case "mcp":
      return <McpSettings />;
    case "web":
      return <WebSearchSettings />;
    case "external-agents":
      return <ExternalAgentsSettings />;
    case "agents":
      return <AgentsSettings />;
    case "workflows":
      return <WorkflowsSettings />;
    case "memory":
      return <MemorySettings />;
    case "instincts":
      return <InstinctsSettings />;
    case "skills":
      return <SkillsSettings />;
    case "knowledge":
      return <KnowledgeSettings />;
    case "folders":
      return <ContextFoldersSettings />;
    case "permissions":
      return <PermissionsSettings />;
    case "hooks":
      return <HooksSettings />;
    case "env":
      return <EnvVarsSettings />;
    case "usage":
      return <UsageSettings />;
    case "session-files":
      return <SessionFilesSettings />;
    case "synthesis-quality":
      return <SynthesisQualitySettings />;
    default:
      return null;
  }
}

export function SettingsView({ group, sub }: { group: string; sub?: string }) {
  const t = useTranslations("settings.view");
  const g = getGroup(group);
  const scrollPanel = useRef<HTMLDivElement>(null);
  function returnToTop() {
    if (scrollPanel.current) scrollPanel.current.scrollTop = 0;
    const { pathname, search, hash } = window.location;
    if (hash) window.history.replaceState(null, "", `${pathname}${search}`);
  }
  return (
    <div className="flex min-w-0 flex-1">
      <SettingsNav active={group} onReselect={group === "general" ? returnToTop : undefined} />
      <div ref={scrollPanel} className="min-w-0 flex-1 overflow-y-auto">
        {/* settings.json 损坏（health 三态探测）：所有分组顶部统一挂恢复横幅——
            锁写期间用户在这里拿到备份/手动修复/UI 修复的可操作步骤（契约 §5）。 */}
        <SettingsCorruptBanner variant="panel" />
        {!g ? (
          <div className="px-8 py-10 text-sm text-faint">{t("unknownTab", { tab: group })}</div>
        ) : g.id === "general" ? (
          // 单页分组：旧 notifications / floating / tool-labels 锚点在此落地
          <div>
            <GeneralSettings />
            <div id="experimental" className="border-t border-line">
              <ExperimentalSettings />
            </div>
            <div id="notifications" className="border-t border-line">
              <NotificationsSettings />
            </div>
            <div id="floating" className="border-t border-line">
              <FloatingSettings />
            </div>
            <div id="tool-labels" className="border-t border-line">
              <ToolLabelsSettings />
            </div>
          </div>
        ) : g.id === "diagnostics" ? (
          // P4-1 内置体检：单页分组；id 供侧栏角标滚动定位（P4-2）。
          <div id="diagnostics" className="scroll-mt-4">
            <DiagnosticsSettings />
          </div>
        ) : !isValidSub(g, sub ?? defaultTab(g)) ? (
          <div className="px-8 py-10 text-sm text-faint">{t("unknownTab", { tab: sub ?? group })}</div>
        ) : (
          <>
            <SettingsTabs group={g} active={sub ?? defaultTab(g)} />
            <TabPanel tab={sub ?? defaultTab(g)} />
          </>
        )}
      </div>
    </div>
  );
}
