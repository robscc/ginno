"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { AlertCircle, Keyboard, RotateCcw } from "lucide-react";
import { invoke } from "@tauri-apps/api/core";
import { isDesktop } from "@/lib/desktop";
import { SettingsCard, SettingsGroup, SettingsRow, SettingsSwitchRow } from "./GeneralSettingsLayout";
import styles from "./GeneralSettingsLayout.module.css";
import {
  DEFAULT_FLOATING,
  eventToAccelerator,
  formatAccelerator,
  loadPinPrefs,
  queryHotkeyActive,
  savePinPrefs,
  type FloatingPrefs,
} from "@/lib/pinPrefs";

/**
 * Settings → 悬浮窗. Persists the `floating` key of ~/.ginno/settings.json
 * via lib/pinPrefs.ts (same read-modify-write pattern as Notifications);
 * every save pushes the Rust-relevant subset (hotkey / spaces / fullscreen
 * policy / click-through) to the desktop shell via `pin_apply_prefs`, which
 * reports back whether the hotkey actually registered so we can warn about
 * conflicts (⌃⌥Space etc. colliding with macOS input-source switching).
 */
export function FloatingSettings() {
  const t = useTranslations("settings.floating");
  const [prefs, setPrefs] = useState<FloatingPrefs | null>(null);
  const [hotkeyActive, setHotkeyActive] = useState(true);
  const [msg, setMsg] = useState("");

  useEffect(() => {
    void loadPinPrefs().then((p) => {
      setPrefs(p);
      // Reflect whether the shell currently has a LIVE registration.
      void queryHotkeyActive().then(setHotkeyActive);
    });
  }, []);

  const save = useCallback(
    async (patch: Partial<FloatingPrefs>) => {
      if (!prefs) return;
      const prev = prefs;
      setPrefs({ ...prefs, ...patch });
      setMsg("");
      try {
        const { prefs: p, hotkeyOk } = await savePinPrefs(patch);
        setPrefs(p);
        // enabled also changes registration state (off ⇒ no hotkey at all,
        // on ⇒ fresh register attempt), so refresh the warn banner for both.
        if ("hotkey" in patch || "enabled" in patch) setHotkeyActive(hotkeyOk);
        setMsg(
          "hotkey" in patch && !hotkeyOk
            ? t("savedHotkeyConflict")
            : t("saved"),
        );
      } catch {
        setPrefs(prev);
        setMsg(t("saveFailed"));
      }
    },
    [prefs, t],
  );

  function toggleNow() {
    if (!isDesktop()) {
      setMsg(t("desktopOnly"));
      return;
    }
    invoke("pin_toggle").catch(() => setMsg(t("unavailable")));
  }

  return (
    <SettingsGroup id="floating" title={t("title")} description={t("description")}>
      {!prefs ? <p className={styles.description}>{t("loading")}</p> : (
        <SettingsCard>
          <SettingsSwitchRow id="pin-enabled" label={t("enabledLabel")} description={t("enabledHelp")}
            checked={prefs.enabled} onChange={(enabled) => void save({ enabled })} />
          {!hotkeyActive && prefs.enabled && (
            <div className={`${styles.block} flex items-start gap-2 bg-yellow/10 text-xs leading-relaxed text-yellow`}>
              <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{t("hotkeyWarn", { hotkey: formatAccelerator(prefs.hotkey) })}</span>
            </div>
          )}
          <div className={styles.block}>
            <button type="button" onClick={toggleNow}
              className="rounded-lg border border-line px-3 py-1.5 text-xs text-muted hover:border-violet hover:text-txt">
              {t("toggleButton")}
            </button>
            <p className={styles.description}>{t("toggleHelp")}</p>
          </div>
          <div className={styles.block}>
            <p className={styles.label}>{t("hotkeyLabel")}</p>
            <div className="mt-1 flex items-center gap-2">
              <HotkeyRecorder value={prefs.hotkey} onCommit={(hotkey) => void save({ hotkey })} />
              <button
                type="button"
                onClick={() => void save({ hotkey: DEFAULT_FLOATING.hotkey })}
                title={t("resetTitle", { hotkey: formatAccelerator(DEFAULT_FLOATING.hotkey) })}
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-line text-muted hover:text-txt"
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden />
              </button>
            </div>
            <p className={styles.description}>{t("hotkeyHelp", { hotkey: formatAccelerator(DEFAULT_FLOATING.hotkey) })}</p>
          </div>
          <SettingsRow label={<label htmlFor="pin-default-mode">{t("defaultModeLabel")}</label>}
            description={t("defaultModeHelp")} descriptionId="pin-default-mode-help">
            <select
              id="pin-default-mode"
              className="field"
              aria-describedby="pin-default-mode-help"
              value={prefs.defaultMode}
              onChange={(event) => void save({ defaultMode: event.currentTarget.value as FloatingPrefs["defaultMode"] })}
            >
              <option value="quick">{t("modeQuick")}</option>
              <option value="follow">{t("modeFollow")}</option>
            </select>
          </SettingsRow>
          <div className={styles.block}>
            <label className={styles.label} htmlFor="pin-opacity">
              {t("opacityLabel", { value: prefs.inactiveOpacity.toFixed(2) })}
            </label>
            <input id="pin-opacity" type="range" min={0.1} max={1} step={0.05} value={prefs.inactiveOpacity}
              onChange={(event) => void save({ inactiveOpacity: Number(event.currentTarget.value) })}
              className="block w-full max-w-60 accent-violet" />
            <p className={styles.description}>{t("opacityHelp")}</p>
          </div>
          <SettingsSwitchRow id="pin-spaces" label={t("spacesLabel")} checked={prefs.visibleOnAllSpaces}
            onChange={(visibleOnAllSpaces) => void save({ visibleOnAllSpaces })} />
          <SettingsRow label={<label htmlFor="pin-fullscreen">{t("fullscreenLabel")}</label>}>
            <select
              id="pin-fullscreen"
              className="field"
              value={prefs.fullscreenPolicy}
              onChange={(event) => void save({ fullscreenPolicy: event.currentTarget.value as FloatingPrefs["fullscreenPolicy"] })}
            >
              <option value="avoid">{t("fsAvoid")}</option>
              <option value="overlay">{t("fsOverlay")}</option>
            </select>
          </SettingsRow>
          <SettingsSwitchRow id="pin-click-through" label={t("clickThroughLabel")} description={t("clickThroughHelp")}
            checked={prefs.pillClickThrough} onChange={(pillClickThrough) => void save({ pillClickThrough })} />
          <SettingsSwitchRow id="pin-show-on-launch" label={t("showOnLaunchLabel")} checked={prefs.showOnLaunch}
            onChange={(showOnLaunch) => void save({ showOnLaunch })} />
          {msg && <p role="status" className={`${styles.block} text-xs text-muted`}>{msg}</p>}
        </SettingsCard>
      )}
    </SettingsGroup>
  );
}

/**
 * Click-to-record hotkey input. Shows the current accelerator as mac
 * symbols; while recording, the next valid keydown becomes the new value
 * (Esc cancels). Invalid captures (bare modifier, modifier-less letter) are
 * ignored so the field never swallows a half-pressed combo.
 */
function HotkeyRecorder({
  value,
  onCommit,
}: {
  value: string;
  onCommit: (accel: string) => void;
}) {
  const t = useTranslations("settings.floating");
  const [recording, setRecording] = useState(false);
  const btnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!recording) return;
    function onKey(e: KeyboardEvent) {
      e.preventDefault();
      e.stopPropagation();
      if (e.key === "Escape") {
        setRecording(false);
        return;
      }
      const accel = eventToAccelerator(e);
      if (!accel) return; // bare modifier or unsupported key — keep waiting
      setRecording(false);
      if (accel !== value) onCommit(accel);
    }
    // Capture phase so the recorder wins over any other app shortcuts.
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [recording, value, onCommit]);

  useEffect(() => {
    if (recording) btnRef.current?.focus();
  }, [recording]);

  return (
    <button
      ref={btnRef}
      type="button"
      onClick={() => setRecording((r) => !r)}
      onBlur={() => setRecording(false)}
      className={
        "flex h-9 min-w-[140px] flex-1 items-center justify-center gap-2 rounded-lg border px-3 text-sm transition-colors " +
        (recording
          ? "border-violet bg-violet/10 text-txt"
          : "border-line bg-base/60 text-txt hover:border-line2")
      }
    >
      <Keyboard className="h-3.5 w-3.5 shrink-0 text-faint" />
      {recording ? (
        <span className="text-xs text-violet">{t("recording")}</span>
      ) : (
        <span className="font-medium tracking-wide">{formatAccelerator(value)}</span>
      )}
    </button>
  );
}
