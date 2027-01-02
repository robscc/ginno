"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type RefObject } from "react";
import Link from "next/link";
import { getAutostartEnabled, setAutostart } from "@/lib/desktop";
import { ChevronDown, ChevronRight, Eye, EyeOff, GripVertical } from "lucide-react";
import { useTranslations } from "next-intl";
import { useGinno, type RightTab } from "@/lib/store";
import { RIGHT_TAB_BY_ID } from "@/lib/rightTabs";
import { cn } from "@/lib/utils";
import * as api from "@/lib/runtime";
import { useLocaleCtx } from "@/i18n/provider";
import type { LanguageSetting } from "@/i18n/config";
import { readMermaidPref, writeMermaidPref } from "@/lib/mermaidPrefs";
import { readThemePreference, setThemePreference, subscribeThemePreference, THEME_OPTIONS } from "@/lib/themeInit";
import { backgroundTaskConcurrency, isPreferenceInteger, subagentConcurrency } from "./numberPreferences";
import { NumberPreference, PreferenceFeedback, usePreferenceSave, useStoredPreference } from "./PreferenceField";
import { SettingsCard, SettingsGroup, SettingsRow, SettingsSwitchRow } from "./GeneralSettingsLayout";
import styles from "./GeneralSettingsLayout.module.css";
import { FloatingSettings } from "./FloatingSettings";
import { NotificationsSettings } from "./NotificationsSettings";
import { ShellHandoffCommandsSettings } from "./ShellHandoffCommandsSettings";
import { ToolLabelsSettings } from "./ToolLabelsSettings";
import { ScenesSettings } from "./ScenesSettings";
import { applyOperationMotion, readOperationMotion } from "@/lib/operationMotion";
import {
  FONT_DEFAULT,
  FONT_FAMILY_ORDER,
  FONT_FAMILY_STACKS,
  FONT_SIZE_ORDER,
  readFontPrefs,
  writeFontPrefs,
  type FontFamily,
  type FontPrefs,
} from "@/lib/fontPrefs";

/**
 * 开机自启动（reboot-resume 地基）：开关态以 SMAppService 注册态为唯一
 * 真源——每次 mount 实时查询、切换后回读校验，不缓存任何本地布尔。
 * 用户在 系统设置→通用→登录项 手动关掉 Ginno（状态漂移）时，这里如实
 * 显示系统真态，可一键重新注册同步。注册失败（策略禁用/待批准）以
 * 行内红字呈现。非 Tauri 壳（浏览器 dev）整个 section 隐藏。
 */
function AutostartSection() {
  const tSettings = useTranslations("settings");
  const [sysOn, setSysOn] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const refresh = useCallback(() => {
    void getAutostartEnabled().then(setSysOn);
  }, []);
  useEffect(refresh, [refresh]);

  if (sysOn === null) return null; // 非 desktop / 桥不可用：隐藏

  const flip = async (next: boolean) => {
    setBusy(true);
    setErr(null);
    const r = await setAutostart(next);
    if (!r.ok) {
      setErr(tSettings("autostart.errFailed"));
    }
    // 回读系统真态而非信任本地结果：漂移/失败场景下 UI 永远与
    // SMAppService 一致。
    const v = await getAutostartEnabled();
    setSysOn(v);
    setBusy(false);
  };

  return (
    <SettingsRow
      label={tSettings("autostart.label")}
      description={tSettings("autostart.hint")}
      descriptionId="autostart-hint"
    >
      <div className="flex items-center gap-2">
        <button
          type="button"
          role="switch"
          aria-label={tSettings("autostart.label")}
          aria-checked={sysOn}
          aria-describedby="autostart-hint"
          onClick={() => void flip(!sysOn)}
          disabled={busy}
          title={tSettings("autostart.title")}
          className={`flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition-colors disabled:opacity-50 ${
            sysOn
              ? "border-green/50 bg-green/10 text-green"
              : "border-line2 text-faint hover:text-muted"
          }`}
        >
          <span
            className={`h-1.5 w-1.5 rounded-full ${sysOn ? "bg-green" : "bg-faint"}`}
          />
          {sysOn ? tSettings("autostart.on") : tSettings("autostart.off")}
        </button>
        <button
          type="button"
          onClick={refresh}
          disabled={busy}
          aria-label={tSettings("autostart.refresh")}
          title={tSettings("autostart.refresh")}
          className="rounded-md px-1.5 py-0.5 text-xs text-faint hover:text-muted disabled:opacity-50"
        >
          ↻
        </button>
      </div>
      {err && <div role="alert" className="mt-1 text-xs text-red">{err}</div>}
    </SettingsRow>
  );
}

/**
 * Right-panel tab rows: pointer-event drag to reorder (HTML5 drag-and-drop is a
 * dead end here — `dragDropEnabled: true` in tauri.conf.json makes the native
 * webview swallow dragstart/dragover, and turning it off would break the app's
 * file-drop feature) plus an eye to toggle visibility.
 *
 * One row per tab in the FULL order (`rightTabOrder`), so a hidden tab keeps its
 * slot and can be re-shown in place rather than jumping to the end.
 */
function RightTabsSection() {
  const g = useGinno();
  // right 域文案：tab 标签（right.tabs.* 注册表 key 引用）+ 排序列表自身的
  // 标题/提示/aria（同域追加，Settings 页与右栏 dock 共用一套 tab 名）。
  const tr = useTranslations("right");
  const [message, setMessage] = useState("");
  const [dragId, setDragId] = useState<RightTab | null>(null);
  // Insertion slot 0..N in the *current* order while dragging; null = not dragging.
  const [dropSlot, setDropSlot] = useState<number | null>(null);
  // Measured row elements, keyed by tab id — the pointer is tracked against their
  // midpoints instead of doing per-pixel index math.
  const rowsRef = useRef<Partial<Record<RightTab, HTMLDivElement | null>>>({});
  const dragging = useRef<RightTab | null>(null);
  const releaseBodyLock = useRef<() => void>(() => {});

  const order = g.rightTabOrder;
  const hidden = new Set(g.rightTabsHidden);
  // The store refuses to hide the last visible tab (an empty strip would leave
  // the panel with nothing to click), so reflect that here instead of offering a
  // silent no-op.
  const canHide = g.visibleRightTabs.length > 1;

  // The section can unmount mid-drag (user switches settings pages): still release
  // the body-level select/cursor lock.
  useEffect(() => {
    return () => {
      if (dragging.current) releaseBodyLock.current();
    };
  }, []);

  /** Insertion slot for a pointer y: how many rows the pointer is past (0..N). */
  function slotAt(y: number): number {
    let slot = 0;
    for (const id of order) {
      const el = rowsRef.current[id];
      if (!el) continue;
      const r = el.getBoundingClientRect();
      if (y > r.top + r.height / 2) slot++;
    }
    return slot;
  }

  /** Move `id` to insertion slot `slot`, accounting for its own removal. */
  function commitSlot(id: RightTab, slot: number) {
    const from = order.indexOf(id);
    if (from < 0) return;
    const to = slot > from ? slot - 1 : slot;
    if (to === from) return;
    const next = order.slice();
    next.splice(from, 1);
    next.splice(to, 0, id);
    g.setRightTabOrder(next);
  }

  function toggle(id: RightTab) {
    const isHidden = hidden.has(id);
    if (!isHidden && !canHide) {
      setMessage(tr("tabs.lastVisible"));
      return;
    }
    g.setRightTabHidden(id, !isHidden);
  }

  function startDrag(e: React.PointerEvent<HTMLElement>, id: RightTab) {
    e.stopPropagation();
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    dragging.current = id;
    setDragId(id);
    setDropSlot(order.indexOf(id));
    // Lock the page against text selection and stray cursors while dragging;
    // restored when the drag ends or the section unmounts.
    document.body.classList.add("select-none");
    const prevCursor = document.body.style.cursor;
    document.body.style.cursor = "grabbing";
    releaseBodyLock.current = () => {
      document.body.classList.remove("select-none");
      document.body.style.cursor = prevCursor;
    };
  }

  function moveDrag(e: React.PointerEvent<HTMLElement>) {
    if (!dragging.current) return;
    setDropSlot(slotAt(e.clientY));
  }

  function endDrag(e: React.PointerEvent<HTMLElement>, cancelled: boolean) {
    const id = dragging.current;
    if (!id) return;
    dragging.current = null;
    setDragId(null);
    setDropSlot(null);
    releaseBodyLock.current();
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // capture already released (e.g. pointercancel)
    }
    // A cancelled gesture is discarded; a real drop commits the pending slot.
    if (!cancelled) commitSlot(id, slotAt(e.clientY));
  }

  /** Arrow keys move the focused row one slot; Space/Enter toggles visibility. */
  function onRowKeyDown(e: React.KeyboardEvent<HTMLDivElement>, id: RightTab, index: number) {
    // The eye button owns its own keys — don't toggle twice on Space/Enter.
    if (e.target !== e.currentTarget) return;
    if (e.key === "ArrowUp" && index > 0) {
      e.preventDefault();
      const next = order.slice();
      next.splice(index, 1);
      next.splice(index - 1, 0, id);
      g.setRightTabOrder(next);
    } else if (e.key === "ArrowDown" && index < order.length - 1) {
      e.preventDefault();
      const next = order.slice();
      next.splice(index, 1);
      next.splice(index + 1, 0, id);
      g.setRightTabOrder(next);
    } else if (e.key === " " || e.key === "Enter") {
      e.preventDefault();
      toggle(id);
    }
  }

  return (
    <div>
      <p className="text-xs text-muted">{tr("tabs.settingsHint")}</p>
      <div
        role="list"
        aria-label={tr("tabs.settingsListLabel")}
        className="relative mt-2 flex flex-col gap-1"
      >
        {order.map((id, i) => {
          const meta = RIGHT_TAB_BY_ID[id];
          const Icon = meta.icon;
          const label = tr(meta.labelKey);
          const isHidden = hidden.has(id);
          const locked = !isHidden && !canHide;
          return (
            <div key={id} className="relative">
              {dropSlot === i && (
                <span
                  aria-hidden
                  className="pointer-events-none absolute -top-[3px] inset-x-0 h-0.5 rounded-full bg-violet"
                />
              )}
              <div
                ref={(el) => {
                  rowsRef.current[id] = el;
                }}
                role="listitem"
                tabIndex={0}
                aria-label={tr("tabs.rowLabel", {
                  tab: label,
                  index: i + 1,
                  total: order.length,
                  state: isHidden ? tr("tabs.stateHidden") : tr("tabs.stateVisible"),
                })}
                onKeyDown={(e) => onRowKeyDown(e, id, i)}
                className={cn(
                  "flex items-center gap-2 rounded-lg border bg-base/40 px-2 py-1.5 outline-none transition-colors focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-violet/60",
                  dragId === id ? "border-violet bg-base/60" : "border-line hover:border-line2",
                )}
              >
                <span
                  role="button"
                  tabIndex={-1}
                  aria-label={tr("tabs.dragHandle", { tab: label })}
                  onPointerDown={(e) => startDrag(e, id)}
                  onPointerMove={moveDrag}
                  onPointerUp={(e) => endDrag(e, false)}
                  onPointerCancel={(e) => endDrag(e, true)}
                  className={cn(
                    "flex shrink-0 cursor-grab touch-none items-center rounded p-0.5 text-faint hover:text-txt",
                    dragId === id && "cursor-grabbing text-txt",
                  )}
                >
                  <GripVertical size={14} aria-hidden />
                </span>
                <Icon size={14} aria-hidden className={isHidden ? "text-faint" : "text-muted"} />
                <span className={cn("flex-1 truncate text-sm", isHidden ? "text-faint" : "text-txt")}>
                  {label}
                </span>
                <button
                  type="button"
                  disabled={locked}
                  title={locked ? tr("tabs.lastVisible") : undefined}
                  aria-label={
                    isHidden ? tr("tabs.showTab", { tab: label }) : tr("tabs.hideTab", { tab: label })
                  }
                  onClick={() => toggle(id)}
                  className={cn(
                    "shrink-0 rounded p-1 transition-colors",
                    locked ? "cursor-not-allowed text-faint" : "text-muted hover:text-txt",
                  )}
                >
                  {isHidden ? <EyeOff size={14} aria-hidden /> : <Eye size={14} aria-hidden />}
                </button>
              </div>
            </div>
          );
        })}
        {dropSlot === order.length && (
          <span
            aria-hidden
            className="pointer-events-none absolute -bottom-[3px] inset-x-0 h-0.5 rounded-full bg-violet"
          />
        )}
      </div>
      <div className="mt-2 flex items-center gap-3">
        <button
          type="button"
          onClick={() => {
            g.resetRightTabs();
            setMessage(tr("tabs.resetToast"));
          }}
          className="rounded-lg border border-line px-3 py-1.5 text-xs text-muted transition-colors hover:text-txt"
        >
          {tr("tabs.reset")}
        </button>
        <span className="text-xs text-muted">
          {tr("tabs.visibleCount", { visible: g.visibleRightTabs.length, total: order.length })}
        </span>
      </div>
      <div role="status" className="text-xs text-muted">{message}</div>
    </div>
  );
}

const GENERAL_SECTIONS = ["appearance", "startup", "conversation", "notifications", "floating", "scenes", "advanced"] as const;
type GeneralSection = (typeof GENERAL_SECTIONS)[number];
const RESTART_OPTIONS: api.RestartRecovery[] = ["notify", "auto", "off"];

function AppearanceSettings() {
  const t = useTranslations("settings");
  const { languageSetting, setLocale } = useLocaleCtx();
  const language = usePreferenceSave(languageSetting, setLocale);
  const theme = useSyncExternalStore(subscribeThemePreference, readThemePreference, () => "system");
  const [font, setFont] = useState<FontPrefs>(FONT_DEFAULT);
  useEffect(() => setFont(readFontPrefs()), []);

  return (
    <SettingsGroup id="appearance" title={t("general.appearance")}>
      <SettingsCard>
        <SettingsRow label={<span id="general-theme-label">{t("general.themeLabel")}</span>}>
          <div className={`${styles.segments} ${styles.themeOptions}`} role="radiogroup" aria-labelledby="general-theme-label">
            {THEME_OPTIONS.map((option) => (
              <label key={option} className="cursor-pointer">
                <input
                  className="sr-only"
                  type="radio"
                  name="appearance-theme"
                  value={option}
                  checked={theme === option}
                  onChange={() => setThemePreference(option)}
                />
                <span>{t(`general.theme.${option}`)}</span>
              </label>
            ))}
          </div>
        </SettingsRow>
        <SettingsRow
          label={<label htmlFor="general-language">{t("language.label")}</label>}
          description={t("language.help")}
          descriptionId="general-language-help"
        >
          <select
            id="general-language"
            className="field"
            value={language.value}
            disabled={language.status === "saving"}
            aria-describedby="general-language-help general-language-status"
            onChange={(e) => void language.save(e.currentTarget.value as LanguageSetting)}
          >
            <option value="auto">{t("language.auto")}</option>
            <option value="en">{t("language.en")}</option>
            <option value="zh-CN">{t("language.zh-CN")}</option>
          </select>
          <PreferenceFeedback id="general-language-status" status={language.status} retry={language.retry} />
        </SettingsRow>
        <SettingsRow label={<label htmlFor="general-font">{t("general.fontLabel")}</label>}>
          <select
            id="general-font"
            className="field"
            value={font.family}
            onChange={(e) => setFont(writeFontPrefs({ family: e.currentTarget.value as FontFamily }))}
            data-testid="font-family-select"
          >
            {FONT_FAMILY_ORDER.map((family) => (
              <option key={family} value={family}>{t(`general.fontFamily.${family}`)}</option>
            ))}
          </select>
        </SettingsRow>
        <SettingsRow label={<span id="general-font-size">{t("general.fontSizeLabel")}</span>}>
          <div className={styles.segments} role="group" aria-labelledby="general-font-size">
            {FONT_SIZE_ORDER.map((size) => (
              <button
                key={size}
                type="button"
                onClick={() => setFont(writeFontPrefs({ size }))}
                aria-pressed={font.size === size}
                data-testid={`font-size-${size}`}
              >
                {t(`general.fontSize.${size}`)}
              </button>
            ))}
          </div>
        </SettingsRow>
        <p className={styles.fontPreview} style={{ fontFamily: FONT_FAMILY_STACKS[font.family] }} data-testid="font-preview">
          {t("general.fontPreview")}
        </p>
      </SettingsCard>
    </SettingsGroup>
  );
}

function RestartRecoverySetting({ initial }: { initial: api.RestartRecovery }) {
  const t = useTranslations("settings.general");
  const recovery = useStoredPreference(initial, (mode) => api.patchSettings({ restart_recovery: mode }));
  return (
    <SettingsRow
      label={<label htmlFor="restart-recovery">{t("lastwordsLabel")}</label>}
      description={t("lastwordsHelp")}
      descriptionId="restart-recovery-help"
    >
      <select
        id="restart-recovery"
        className="field"
        value={recovery.value}
        disabled={recovery.status === "saving"}
        aria-describedby="restart-recovery-help restart-recovery-status"
        onChange={(event) => void recovery.save(event.currentTarget.value as api.RestartRecovery)}
      >
        {RESTART_OPTIONS.map((mode) => (
          <option key={mode} value={mode}>{t(`recovery.${mode}`)}</option>
        ))}
      </select>
      <PreferenceFeedback id="restart-recovery-status" status={recovery.status} retry={recovery.retry} />
    </SettingsRow>
  );
}

function ConversationSettings() {
  const t = useTranslations("settings.general");
  const tr = useTranslations("right");
  const [motion, setMotion] = useState(true);
  const [mermaid, setMermaid] = useState(true);
  useEffect(() => {
    setMotion(readOperationMotion());
    setMermaid(readMermaidPref());
  }, []);

  return (
    <SettingsGroup id="conversation" title={t("sections.conversation")}>
      <SettingsCard>
        <SettingsSwitchRow id="general-operation-motion" label={t("operationMotion")} checked={motion} onChange={(checked) => {
          setMotion(checked);
          applyOperationMotion(checked);
        }} />
        <SettingsSwitchRow id="general-mermaid" label={t("mermaidLabel")} description={t("mermaidHelp")} checked={mermaid} onChange={(checked) => {
          setMermaid(checked);
          writeMermaidPref(checked);
        }} />
        <details className={styles.disclosure}>
          <summary>
            {tr("tabs.customize")}
            <ChevronDown aria-hidden size={16} className="text-muted" />
          </summary>
          <div className="px-3 pb-3">
            <RightTabsSection />
          </div>
        </details>
      </SettingsCard>
    </SettingsGroup>
  );
}

interface RuntimePreferences {
  concurrency: number;
  backgroundConcurrency: number;
  logDays: number;
  rtk: boolean;
  toolDisclosure: boolean;
  toolOutputOffload: boolean;
  recovery: api.RestartRecovery;
}

function readRuntimePreferences(settings: Record<string, unknown>): RuntimePreferences {
  const background = (settings.background_tasks as { max_concurrent?: unknown })?.max_concurrent;
  const concurrency = (settings.subagent as { max_concurrent?: unknown })?.max_concurrent;
  const context = settings.context as {
    log_retention_days?: unknown; tool_disclosure?: unknown; tool_output_offload?: unknown;
  } | undefined;
  const logDays = context?.log_retention_days;
  const rtk = (settings.rtk as { enabled?: unknown })?.enabled;
  const recovery = (settings.devswap as { lastwords?: { mode?: unknown } })?.lastwords?.mode;
  return {
    backgroundConcurrency: isPreferenceInteger(background, backgroundTaskConcurrency)
      ? background : backgroundTaskConcurrency.defaultValue,
    concurrency: isPreferenceInteger(concurrency, subagentConcurrency) ? concurrency : subagentConcurrency.defaultValue,
    logDays: typeof logDays === "number" ? logDays : 7,
    rtk: rtk !== false,
    toolDisclosure: context?.tool_disclosure === "auto",
    toolOutputOffload: context?.tool_output_offload === "spill",
    recovery: recovery === "off" || recovery === "auto" ? recovery : "notify",
  };
}

function AdvancedRuntimeSettings({ initial }: { initial: RuntimePreferences }) {
  const t = useTranslations("settings.general");
  const concurrency = useStoredPreference(initial.concurrency, (next) => api.patchSettings({ subagent_max_concurrent: next }));
  const background = useStoredPreference(initial.backgroundConcurrency,
    (next) => api.patchSettings({ background_tasks_max_concurrent: next }));
  const logs = useStoredPreference(initial.logDays, (next) => api.patchSettings({ log_retention_days: next }));
  const rtk = useStoredPreference(initial.rtk, (next) => api.patchSettings({ rtk_enabled: next }));
  const toolDisclosure = useStoredPreference(initial.toolDisclosure,
    (next) => api.patchSettings({ tool_disclosure: next ? "auto" : "full" }));
  const toolOutputOffload = useStoredPreference(initial.toolOutputOffload,
    (next) => api.patchSettings({ tool_output_offload: next ? "spill" : "off" }));
  const cleanupEnabled = logs.value > 0;
  return (
    <>
      <NumberPreference
        id="subagent-max-concurrent"
        label={t("subLabel")}
        help={t("subHelp", subagentConcurrency)}
        min={subagentConcurrency.min}
        max={subagentConcurrency.max}
        preference={concurrency}
      />
      <NumberPreference
        id="background-tasks-max-concurrent"
        label={t("backgroundConcurrencyLabel")}
        help={t("backgroundConcurrencyHelp", backgroundTaskConcurrency)}
        min={backgroundTaskConcurrency.min}
        max={backgroundTaskConcurrency.max}
        preference={background}
      />
      <NumberPreference
        id="log-retention-days"
        label={t("logLabel")}
        help={t("logHelp")}
        min={1}
        max={90}
        preference={logs}
        disabled={!cleanupEnabled}
      >
        <label className="flex items-center gap-2 text-sm text-txt">
          <input
            type="checkbox"
            checked={cleanupEnabled}
            disabled={logs.status === "saving"}
            aria-describedby="log-retention-days-help log-retention-days-status"
            onChange={(event) => void logs.save(event.currentTarget.checked ? 7 : 0)}
          />
          {t("logCleanup")}
        </label>
      </NumberPreference>
      <SettingsSwitchRow
        id="general-rtk"
        label={t("rtkLabel")}
        description={t("rtkHelp")}
        checked={rtk.value}
        disabled={rtk.status === "saving"}
        statusId="general-rtk-status"
        onChange={(checked) => void rtk.save(checked)}
      >
        <PreferenceFeedback id="general-rtk-status" status={rtk.status} retry={rtk.retry} />
      </SettingsSwitchRow>
      <SettingsSwitchRow id="general-tool-disclosure" label={t("toolDisclosureLabel")}
        description={t("toolDisclosureHelp")} checked={toolDisclosure.value}
        disabled={toolDisclosure.status === "saving"} statusId="general-tool-disclosure-status"
        onChange={(checked) => void toolDisclosure.save(checked)}>
        <PreferenceFeedback id="general-tool-disclosure-status" status={toolDisclosure.status} retry={toolDisclosure.retry} />
      </SettingsSwitchRow>
      <SettingsSwitchRow id="general-tool-output-offload" label={t("toolOutputOffloadLabel")}
        description={t("toolOutputOffloadHelp")} checked={toolOutputOffload.value}
        disabled={toolOutputOffload.status === "saving"} statusId="general-tool-output-offload-status"
        onChange={(checked) => void toolOutputOffload.save(checked)}>
        <PreferenceFeedback id="general-tool-output-offload-status" status={toolOutputOffload.status} retry={toolOutputOffload.retry} />
      </SettingsSwitchRow>
    </>
  );
}

function GeneralSettingsHeader({ scrollPanel }: { scrollPanel: RefObject<HTMLDivElement> }) {
  const t = useTranslations("settings.general");
  const headerRef = useRef<HTMLElement>(null);
  const [activeSection, setActiveSection] = useState<GeneralSection>("appearance");

  useEffect(() => {
    const header = headerRef.current;
    const panel = scrollPanel.current;
    if (!header || !panel) return;
    const sections = GENERAL_SECTIONS.map((id) => ({ id, element: document.getElementById(id) }));
    let pendingAnchor = "";

    const updateActiveSection = () => {
      const boundary = header.getBoundingClientRect().bottom + 18;
      let current: GeneralSection = "appearance";
      for (const { id, element } of sections) {
        if (element && element.getBoundingClientRect().top <= boundary) current = id;
      }
      setActiveSection(current);
    };

    // A bookmark can land before the panels fetch their settings. Keep its
    // heading aligned as the loading panels grow, until the user takes over.
    const alignAnchor = () => {
      const offset = header.offsetHeight + 6;
      panel.style.scrollPaddingBlockStart = `${offset}px`;
      if (pendingAnchor && pendingAnchor === window.location.hash) {
        const target = document.getElementById(pendingAnchor.slice(1));
        if (target && panel.contains(target)) {
          panel.scrollTop += target.getBoundingClientRect().top - panel.getBoundingClientRect().top - offset;
        }
      }
      updateActiveSection();
    };
    const readAnchor = () => {
      if (window.location.hash === "#experimental") {
        window.history.replaceState(window.history.state, "", "#advanced");
      }
      pendingAnchor = window.location.hash;
      alignAnchor();
    };
    const releaseAnchor = () => { pendingAnchor = ""; };
    const observer = new ResizeObserver(alignAnchor);
    observer.observe(header);
    for (const { element } of sections) if (element) observer.observe(element);
    readAnchor();
    window.addEventListener("hashchange", readAnchor);
    panel.addEventListener("scroll", updateActiveSection, { passive: true });
    panel.addEventListener("wheel", releaseAnchor, { passive: true });
    panel.addEventListener("pointerdown", releaseAnchor);
    panel.addEventListener("keydown", releaseAnchor);
    return () => {
      observer.disconnect();
      window.removeEventListener("hashchange", readAnchor);
      panel.removeEventListener("scroll", updateActiveSection);
      panel.removeEventListener("wheel", releaseAnchor);
      panel.removeEventListener("pointerdown", releaseAnchor);
      panel.removeEventListener("keydown", releaseAnchor);
      panel.style.removeProperty("scroll-padding-block-start");
    };
  }, [scrollPanel]);

  return (
    <header ref={headerRef} className={styles.header}>
      <h2 className={styles.title}>{t("title")}</h2>
      <nav aria-label={t("sectionNav")} className={styles.quickNav}>
        {GENERAL_SECTIONS.map((section) => (
          <a key={section} href={`#${section}`} aria-current={section === activeSection ? "location" : undefined}>
            {section === "appearance" || section === "startup" ? t(section) : t(`sections.${section}`)}
          </a>
        ))}
      </nav>
    </header>
  );
}

export function GeneralSettings({ scrollPanel }: { scrollPanel: RefObject<HTMLDivElement> }) {
  const t = useTranslations("settings.general");
  const saveText = useTranslations("settings.preferenceSave");
  const [preferences, setPreferences] = useState<RuntimePreferences>();
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [loadFailed, setLoadFailed] = useState(false);
  useEffect(() => {
    let active = true;
    api.getSettings().then((settings) => {
      if (!active) return;
      if (settings.parseError !== undefined) setLoadFailed(true);
      else setPreferences(readRuntimePreferences(settings));
    }, () => {
      if (active) setLoadFailed(true);
    });
    return () => { active = false; };
  }, [loadAttempt]);

  function retryLoad() {
    setLoadFailed(false);
    setLoadAttempt((value) => value + 1);
  }

  function loadFeedback() {
    return (
      <div className={`${styles.block} text-xs text-muted`}>
        <span role="status">{saveText(loadFailed ? "loadFailed" : "loading")}</span>
        {loadFailed && <button type="button" className="ml-2 text-txt underline" onClick={retryLoad}>{saveText("retry")}</button>}
      </div>
    );
  }

  return (
    <div className={styles.page}>
      <GeneralSettingsHeader scrollPanel={scrollPanel} />
      <AppearanceSettings />
      <SettingsGroup id="startup" title={t("startup")}>
        <SettingsCard>
          <AutostartSection />
          {preferences ? <RestartRecoverySetting initial={preferences.recovery} /> : loadFeedback()}
        </SettingsCard>
      </SettingsGroup>
      <ConversationSettings />
      <NotificationsSettings />
      <FloatingSettings />
      <SettingsGroup id="scenes" title={t("sections.scenes")} description={t("scenes.description")}>
        <SettingsCard>
          <ScenesSettings />
        </SettingsCard>
      </SettingsGroup>
      <SettingsGroup id="advanced" title={t("sections.advanced")}>
        <SettingsCard>
          {preferences ? <AdvancedRuntimeSettings initial={preferences} /> : loadFeedback()}
          <Link href="/settings/knowledge/folders" className={`${styles.action} text-txt underline underline-offset-2`}>
            {t("workingDirLink")}
            <ChevronRight aria-hidden size={16} className="text-muted" />
          </Link>
        </SettingsCard>
        <ShellHandoffCommandsSettings />
        <ToolLabelsSettings />
      </SettingsGroup>
    </div>
  );
}
