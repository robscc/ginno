"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { SettingsCard, SettingsGroup, SettingsRow } from "./GeneralSettingsLayout";
import styles from "./GeneralSettingsLayout.module.css";
import { ShellHandoffCommandsSettings } from "./ShellHandoffCommandsSettings";
import { getCodeModePreference, patchCodeModePreference, type CodeModePreference } from "@/lib/api/settings";

type Status = "loading" | "loadFailed" | "saving" | "saveFailed" | "saved" | "conflict" | "unavailable";

export function ExperimentalSettings() {
  const t = useTranslations("settings.experimental");
  const [preference, setPreference] = useState<CodeModePreference>();
  const [status, setStatus] = useState<Status>("loading");
  const [loadAttempt, setLoadAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    void getCodeModePreference().then(
      value => { if (active) setPreference(value); },
      () => { if (active) setStatus("loadFailed"); },
    );
    return () => { active = false; };
  }, [loadAttempt]);

  async function save(enabled: boolean) {
    if (!preference || status === "saving") return;
    setStatus("saving");
    try {
      setPreference(await patchCodeModePreference(enabled, preference.revision));
      setStatus("saved");
    } catch (error) {
      const code = (error as { ginnoStatus?: number }).ginnoStatus;
      setStatus(code === 409 ? "conflict" : code === 503 ? "unavailable" : "saveFailed");
    }
  }

  function reload() {
    setStatus("loading");
    setPreference(undefined);
    setLoadAttempt(attempt => attempt + 1);
  }

  const unavailable = preference && !preference.available;
  const statusText = !preference || status !== "loading" ? t(status) : null;
  const reloadable = status === "loadFailed" || status === "conflict" || status === "unavailable" || unavailable;
  return (
    <>
    <SettingsGroup id="experimental" title={t("title")} subsection>
      <SettingsCard>
        <SettingsRow
          label={<label htmlFor="experimental-code-mode">{t("codeModeLabel")}</label>}
          description={preference && t(preference.appliesTo === "next_turn" ? "nextTurnScope" : "scope")}
          descriptionId="experimental-code-mode-description"
        >
          <input id="experimental-code-mode" type="checkbox" role="switch" className={styles.switch}
            aria-describedby="experimental-code-mode-description"
            checked={preference?.enabled ?? false}
            disabled={!preference || status === "saving" || (!!unavailable && !preference.enabled)}
            onChange={event => void save(event.currentTarget.checked)} />
          <p role="status" className="text-xs text-muted">
            {statusText ?? (unavailable ? t("unavailable") : null)}
          </p>
          {reloadable && <button type="button" onClick={reload} className="mt-1 text-xs text-violet hover:underline">{t("reload")}</button>}
        </SettingsRow>
      </SettingsCard>
    </SettingsGroup>
    <ShellHandoffCommandsSettings />
    </>
  );
}
