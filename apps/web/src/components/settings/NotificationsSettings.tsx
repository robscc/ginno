"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { notifyNative } from "@/lib/desktop";
import { SettingsCard, SettingsGroup, SettingsRow, SettingsSwitchRow } from "./GeneralSettingsLayout";
import styles from "./GeneralSettingsLayout.module.css";
import {
  KINDS,
  loadNotifyPrefs,
  saveNotifyPrefs,
  SOUND_NAMES,
  type NotifyPrefs,
} from "@/lib/notifyPrefs";

/**
 * Settings → Notifications. Persists to ~/.ginno/settings.json
 * (`notifications` key) via lib/notifyPrefs.ts. The test button bypasses the master switch
 * on purpose: it exists to verify permissions/sound while the switch is off.
 */
export function NotificationsSettings() {
  const t = useTranslations("settings.notifications");
  const [prefs, setPrefs] = useState<NotifyPrefs | null>(null);
  const [msg, setMsg] = useState("");

  useEffect(() => {
    void loadNotifyPrefs().then(setPrefs);
  }, []);

  async function save(patch: Partial<NotifyPrefs>) {
    if (!prefs) return;
    // Reflect immediately; saveNotifyPrefs re-syncs the shared cache only
    // after the write lands, so roll back on failure.
    setPrefs({ ...prefs, ...patch });
    setMsg("");
    try {
      const p = await saveNotifyPrefs(patch);
      setPrefs(p);
      setMsg(t("saved"));
    } catch (e) {
      setPrefs(prefs);
      // settings-integrity：损坏态保存被后端 409 拒绝（文件逐字节保留）——
      // 给专属文案指向设置页顶部的恢复横幅，而非笼统「保存失败」。
      setMsg((e as { ginnoStatus?: number }).ginnoStatus === 409 ? t("saveBlockedCorrupt") : t("saveFailed"));
    }
  }

  function testNotify() {
    if (!prefs) return;
    void notifyNative({
      kind: "test",
      // 显式声明为 test 类：刻意绕过 enabled / kinds / DnD 三层偏好闸门
      // （见 notifyPrefs.osGateOpen）——测试按钮是用户的显式动作，必须在任何
      // 偏好下都给出可见反馈，否则「按了没反应」会被误读成通知系统坏了。
      notifyKind: "test",
      id: "test",
      title: t("testTitle"),
      body: prefs.sound ? t("testBodySound", { sound: prefs.soundName }) : t("testBodySilent"),
      sound: prefs.sound ? prefs.soundName : undefined,
    }).then((sent) => {
      // Plain-browser dev fallback (WKWebView has no Notification API, so in
      // the packaged app notifyNative is the only path anyway).
      if (sent) return;
      if (typeof Notification === "undefined") {
        setMsg(t("testUnavailable"));
        return;
      }
      try {
        new Notification(t("testTitle"), { body: t("testBodyBrowser") });
      } catch {
        setMsg(t("testUnavailable"));
      }
    });
  }

  return (
    <SettingsGroup id="notifications" title={t("title")} description={t("description")}>
      {!prefs ? <p className={styles.description}>{t("loading")}</p> : (
        <SettingsCard>
          <SettingsSwitchRow id="notify-enabled" label={t("enableLabel")} description={t("enableHelp")}
            checked={prefs.enabled} onChange={(enabled) => void save({ enabled })} />
          <SettingsSwitchRow id="notify-sound" label={t("soundLabel")}
            checked={prefs.sound} onChange={(sound) => void save({ sound })} />
          <SettingsRow label={<label htmlFor="notify-sound-name">{t("soundNameLabel")}</label>}
            description={t("soundFailNote")} descriptionId="notify-sound-name-help">
            <select
              id="notify-sound-name"
              className="field"
              aria-describedby="notify-sound-name-help"
              value={prefs.soundName}
              disabled={!prefs.sound}
              onChange={(event) => void save({ soundName: event.currentTarget.value })}
            >
              {SOUND_NAMES.map((sound) => <option key={sound} value={sound}>{sound}</option>)}
            </select>
          </SettingsRow>
          <div role="group" aria-labelledby="notify-kinds-label" className={styles.block}>
            <p id="notify-kinds-label" className={styles.label}>{t("kindsLabel")}</p>
            <p className={styles.description}>{t("kindsHelp")}</p>
            <div className="mt-2 flex flex-wrap gap-x-5 gap-y-1.5">
              {KINDS.map((kind) => (
                <label key={kind} className="flex items-center gap-2 text-xs text-txt">
                  <input
                    type="checkbox"
                    checked={prefs.kinds[kind]}
                    onChange={(event) => void save({ kinds: { ...prefs.kinds, [kind]: event.currentTarget.checked } })}
                  />
                  {t(`kinds.${kind}`)}
                </label>
              ))}
            </div>
          </div>
          <div role="radiogroup" aria-labelledby="notify-privacy-label" className={styles.block}>
            <p id="notify-privacy-label" className={styles.label}>{t("privacyLabel")}</p>
            <div className="mt-2 flex flex-wrap gap-4 text-xs text-txt">
              {(["full", "titleOnly"] as const).map((mode) => (
                <label key={mode} className="flex items-center gap-2">
                  <input
                    type="radio"
                    name="notify-privacy"
                    checked={prefs.privacy === mode}
                    onChange={() => void save({ privacy: mode })}
                  />
                  {t(`privacy.${mode}`)}
                </label>
              ))}
            </div>
            <p className={styles.description}>{t("privacyHelp")}</p>
          </div>
          <SettingsSwitchRow id="notify-dnd" label={t("dndLabel")} description={t("dndHelp")}
            checked={prefs.dnd.enabled} onChange={(enabled) => void save({ dnd: { ...prefs.dnd, enabled } })} />
          {prefs.dnd.enabled && (
            <div className={`${styles.block} flex flex-wrap items-center gap-2 text-sm text-txt`}>
              <input type="time" className="field !w-28" aria-label={t("dndFromLabel")} value={prefs.dnd.from}
                onChange={(event) => void save({ dnd: { ...prefs.dnd, from: event.currentTarget.value } })} />
              <span aria-hidden className="text-muted">→</span>
              <input type="time" className="field !w-28" aria-label={t("dndToLabel")} value={prefs.dnd.to}
                onChange={(event) => void save({ dnd: { ...prefs.dnd, to: event.currentTarget.value } })} />
              <span className="text-xs text-muted">{t("dndWrapNote")}</span>
            </div>
          )}
          <div className={styles.block}>
            <button type="button" onClick={testNotify}
              className="rounded-lg border border-line px-3 py-1.5 text-xs text-muted hover:border-violet hover:text-txt">
              {t("testButton")}
            </button>
            <p className={styles.description}>{t("testHelp")}</p>
            <p role="status" className="text-xs text-muted">{msg}</p>
          </div>
        </SettingsCard>
      )}
    </SettingsGroup>
  );
}
