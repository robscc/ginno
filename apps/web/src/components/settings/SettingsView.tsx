"use client";

import { Suspense, useRef } from "react";
import { useSearchParams, type ReadonlyURLSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { SettingsNav } from "./SettingsNav";
import styles from "./SettingsView.module.css";
import { SettingsTabs } from "./SettingsTabs";
import { defaultTab, getGroup, isValidSub } from "./settingsGroups";
import { RecapSettings } from "./RecapSettings";
import { VoiceSettings } from "./VoiceSettings";
import { ModelApiSettings } from "./ModelApiSettings";
import { SkillsSettings } from "./SkillsSettings";
import { McpSettings } from "./McpSettings";
import { AgentsSettings, type LeaveGuard } from "./AgentsSettings";
import { MemorySettings } from "./MemorySettings";
import { InstinctsSettings } from "./InstinctsSettings";
import { WorkflowsSettings } from "./WorkflowsSettings";
import { GeneralSettings } from "./GeneralSettings";
import { KnowledgeSettings } from "./KnowledgeSettings";
import { ContextFoldersSettings } from "./ContextFoldersSettings";
import { WebSearchSettings } from "./WebSearchSettings";
import { ExternalAgentsSettings } from "./ExternalAgentsSettings";
import { PermissionsSettings } from "./PermissionsSettings";
import { HooksSettings } from "./HooksSettings";
import { EnvVarsSettings } from "./EnvVarsSettings";
import { SessionFilesSettings } from "./SessionFilesSettings";
import { DeviceSyncSettings } from "./DeviceSyncSettings";
import { ProductUsage } from "./usage/ProductUsage";
import { UsageSettings } from "./UsageSettings";
import { SynthesisQualitySettings } from "./SynthesisQualitySettings";
import { DiagnosticsSettings } from "./DiagnosticsSettings";
import AgentMemoryPanel from "./AgentMemoryPanel";
import { SettingsCorruptBanner } from "./SettingsCorruptBanner";

// 按 (group, sub) 渲染对应面板；sub 缺省取分组默认 tab，非法 sub 走 unknownTab 兜底。
const AGENT_QUERY = "agent";

/** 深链里的目标智能体（?agent=<id>）；非法 id 不渲染面板。 */
function readAgentParam(params: ReadonlyURLSearchParams | null): string | null {
  const id = ((params ?? new URLSearchParams(typeof window === "undefined" ? "" : window.location.search)).get("agent") ?? "").trim();
  return /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(id) ? id : null;
}

/** 深链里的智能体记忆面板：经 ``useSearchParams`` 取 ?agent=，同一页面实例里切换 ?agent=
 *  （路由跳转 / history.pushState，Next 14.1+ 两者都会更新）时面板跟着换智能体。
 *  包在 Suspense 里（静态构建对 useSearchParams 的要求）；首屏 fallback 为空，与原先 SSR 不渲染面板一致。 */
function AgentMemoryDeepLink() {
  const agentParam = readAgentParam(useSearchParams());
  return agentParam ? <AgentMemoryPanel agentId={agentParam} /> : null;
}

function TabPanel({ tab, leaveRef }: { tab: string; leaveRef: React.MutableRefObject<LeaveGuard | null> }) {
  const agentParam = tab === "memory" ? readAgentParam(null) : null;
  switch (tab) {
    case "recap":
      return <RecapSettings />;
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
      return <AgentsSettings leaveRef={leaveRef} />;
    case "workflows":
      return <WorkflowsSettings />;
    case "memory":
      // 深链 /settings/agents/memory?agent=<id> 在全局记忆页下方追加该智能体的
      // 私有记忆面板（agent-product-review §6）；无 query 时页面与原先逐字节一致。
      // 面板自行读取/保存，不经 AgentsSettings 的选中态。
      return (
        <>
          <MemorySettings />
          <Suspense fallback={agentParam ? <AgentMemoryPanel agentId={agentParam} /> : null}>
            <AgentMemoryDeepLink />
          </Suspense>
        </>
      );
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
    case "product-usage":
      return <ProductUsage />;
    case "session-files":
      return <SessionFilesSettings />;
    case "devices":
      return <DeviceSyncSettings />;
    case "synthesis-quality":
      return <SynthesisQualitySettings />;
    default:
      return null;
  }
}

export function SettingsView({ group, sub }: { group: string; sub?: string }) {
  const t = useTranslations("settings.view");
  const g = getGroup(group);
  const leaveRef = useRef<LeaveGuard | null>(null);
  const navigate: LeaveGuard = action => leaveRef.current ? leaveRef.current(action) : action();
  const studio = g?.id === "agents" && (sub ?? defaultTab(g)) === "agents";
  const scrollPanel = useRef<HTMLDivElement>(null);
  function returnToTop() {
    if (scrollPanel.current) scrollPanel.current.scrollTop = 0;
    const { pathname, search, hash } = window.location;
    if (hash) window.history.replaceState(null, "", `${pathname}${search}`);
  }
  return (
    <div className={styles.container}>
      <div className={styles.layout}>
        <SettingsNav navigate={navigate} active={group} onReselect={group === "general" ? returnToTop : undefined} />
        <div ref={scrollPanel} className={`min-h-0 min-w-0 flex-1 overflow-y-auto ${studio ? "flex flex-col" : ""}`}>
          {/* settings.json 损坏（health 三态探测）：所有分组顶部统一挂恢复横幅——
              锁写期间用户在这里拿到备份/手动修复/UI 修复的可操作步骤（契约 §5）。 */}
          <SettingsCorruptBanner variant="panel" />
          {!g ? (
            <div className="px-8 py-10 text-sm text-faint">{t("unknownTab", { tab: group })}</div>
          ) : g.id === "general" ? (
            <GeneralSettings scrollPanel={scrollPanel} />
          ) : g.id === "diagnostics" ? (
            // P4-1 内置体检：单页分组；id 供侧栏角标滚动定位（P4-2）。
            <div id="diagnostics" className="scroll-mt-4">
              <DiagnosticsSettings />
            </div>
          ) : !isValidSub(g, sub ?? defaultTab(g)) ? (
            <div className="px-8 py-10 text-sm text-faint">{t("unknownTab", { tab: sub ?? group })}</div>
          ) : (
            <>
              <SettingsTabs navigate={navigate} group={g} active={sub ?? defaultTab(g)} />
              <TabPanel leaveRef={leaveRef} tab={sub ?? defaultTab(g)} />
            </>
          )}
        </div>
      </div>
    </div>
  );
}
