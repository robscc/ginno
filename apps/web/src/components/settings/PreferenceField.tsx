"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { isPreferenceInteger } from "./numberPreferences";
import { SettingsRow } from "./GeneralSettingsLayout";

type SaveStatus = "idle" | "saving" | "saved" | "failed";

export function usePreferenceSave<T>(value: T, persist: (next: T) => Promise<void>) {
  const [status, setStatus] = useState<SaveStatus>("idle");
  const [attempted, setAttempted] = useState(value);
  const busy = useRef(false);

  async function save(next: T) {
    if (busy.current) return;
    if (Object.is(value, next)) {
      setStatus("idle");
      return;
    }
    busy.current = true;
    setAttempted(next);
    setStatus("saving");
    try {
      await persist(next);
      setStatus("saved");
    } catch {
      setStatus("failed");
    } finally {
      busy.current = false;
    }
  }

  return {
    value: status === "saving" ? attempted : value,
    status,
    save,
    retry: () => void save(attempted),
    clearFeedback: () => setStatus("idle"),
  };
}

export function useStoredPreference<T>(initial: T, persist: (next: T) => Promise<void>) {
  const [value, setValue] = useState(initial);
  return usePreferenceSave(value, async (next) => {
    await persist(next);
    setValue(next);
  });
}

export function PreferenceFeedback({
  id, status, retry,
}: {
  id: string;
  status: SaveStatus;
  retry: () => void;
}) {
  const t = useTranslations("settings.preferenceSave");
  return (
    <div className="text-xs text-muted">
      <span id={id} role="status">{status !== "idle" && t(status)}</span>
      {status === "failed" && (
        <button type="button" onClick={retry} className="ml-2 text-txt underline underline-offset-2">
          {t("retry")}
        </button>
      )}
    </div>
  );
}

type NumberPreferenceState = ReturnType<typeof useStoredPreference<number>>;

export function NumberPreference({
  id, label, help, min, max, preference, disabled, children,
}: {
  id: string;
  label: string;
  help: string;
  min: number;
  max: number;
  preference: NumberPreferenceState;
  disabled?: boolean;
  children?: ReactNode;
}) {
  const t = useTranslations("settings.preferenceSave");
  const [draft, setDraft] = useState<string | null>(null);
  const [invalid, setInvalid] = useState(false);
  const { value, status, save, retry, clearFeedback } = preference;
  useEffect(() => {
    if (!disabled) return;
    setDraft(null);
    setInvalid(false);
  }, [disabled]);

  function commit(input: HTMLInputElement) {
    if (disabled || status === "saving") return;
    const raw = input.value.trim();
    const next = Number(raw);
    if (input.validity.badInput || (raw && !isPreferenceInteger(next, { min, max }))) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    setDraft(null);
    if (raw && next !== value) void save(next);
  }

  return (
    <SettingsRow label={<label htmlFor={id}>{label}</label>} description={help} descriptionId={`${id}-help`}>
      {children}
      <input
        id={id}
        type="number"
        min={min}
        max={max}
        value={disabled ? "" : draft ?? String(value)}
        disabled={disabled || status === "saving"}
        aria-invalid={invalid || undefined}
        aria-describedby={`${id}-help ${id}-validation ${id}-status`}
        className="field !w-24 disabled:opacity-60"
        onChange={(event) => {
          setDraft(event.currentTarget.value);
          setInvalid(false);
          clearFeedback();
        }}
        onBlur={(event) => commit(event.currentTarget)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
          event.preventDefault();
          event.currentTarget.blur();
        }}
      />
      <div id={`${id}-validation`} role="status" className="text-xs text-txt">
        {invalid && t("integerRange", { min, max })}
      </div>
      <PreferenceFeedback id={`${id}-status`} status={status} retry={retry} />
    </SettingsRow>
  );
}
