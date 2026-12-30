"use client";

import { useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { RotateCcw, Trash2 } from "lucide-react";
import type { Locale } from "@/i18n/config";
import * as api from "@/lib/runtime";
import {
  defaultToolLabel, readToolLabelOverrides, refreshToolLabels, toolLabelDefaults,
} from "@/lib/toolLabels";
import { SettingsCard, SettingsGroup } from "./GeneralSettingsLayout";
import styles from "./GeneralSettingsLayout.module.css";

function normalizedLabel(value: string): string {
  return value.split("|").map((part) => part.trim()).filter(Boolean).join("|");
}

export function ToolLabelsSettings() {
  const t = useTranslations("tools.ui");
  const locale = useLocale() as Locale;
  const [overrides, setOverrides] = useState<Record<string, string> | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [names, setNames] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [loadFailed, setLoadFailed] = useState(false);
  const [catalogFailed, setCatalogFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [msg, setMsg] = useState("");
  const [newKey, setNewKey] = useState("");
  const [newVal, setNewVal] = useState("");
  const saves = useRef(new Map<string, { value: string | null; promise: Promise<boolean> }>());

  useEffect(() => {
    let active = true;
    api.getSettings().then((settings) => {
      if (settings.parseError) throw new Error("settings unavailable");
      if (active) setOverrides(readToolLabelOverrides(settings.tool_labels));
    }).catch(() => {
      if (active) setLoadFailed(true);
    });
    return () => { active = false; };
  }, [loadAttempt]);

  useEffect(() => {
    let active = true;
    let pending = false;
    async function refreshNames() {
      if (pending || document.visibilityState === "hidden") return;
      pending = true;
      try {
        const discovered = await api.getToolLabelNames();
        if (active) {
          setNames((previous) => previous.length === discovered.length
            && previous.every((name, index) => name === discovered[index]) ? previous : discovered);
          setCatalogFailed(false);
        }
      } catch {
        if (active) setCatalogFailed(true);
      } finally {
        pending = false;
      }
    }
    void refreshNames();
    // Low-frequency poll (15s instead of 5s): each /settings/tool-labels call
    // rebuilds the tool registry (~80ms) server-side; focus still refreshes
    // immediately after returning to the window and new tools show up on the
    // next poll.
    const timer = window.setInterval(refreshNames, 15000);
    window.addEventListener("focus", refreshNames);
    return () => {
      active = false;
      window.clearInterval(timer);
      window.removeEventListener("focus", refreshNames);
    };
  }, []);

  async function save(key: string, value: string | null): Promise<boolean> {
    if (!overrides) return false;
    const previous = saves.current.get(key);
    if (previous?.value === value) return previous.promise;
    if (!previous && (Object.hasOwn(overrides, key) ? overrides[key] : null) === value) return true;

    const promise = Promise.resolve(previous?.promise).then(async () => {
      setMsg("");
      try {
        await api.patchSettings({ tool_label_changes: { [key]: value } });
        setOverrides((current) => {
          if (value !== null) return { ...current, [key]: value };
          const next = { ...current };
          delete next[key];
          return next;
        });
        setMsg(t("saved"));
        void refreshToolLabels();
        return true;
      } catch {
        setMsg(t("saveFailed"));
        return false;
      } finally {
        if (saves.current.get(key)?.promise === promise) saves.current.delete(key);
      }
    });
    saves.current.set(key, { value, promise });
    return promise;
  }

  function clearDraft(key: string, submitted: string | undefined) {
    setDrafts((current) => {
      if (!Object.hasOwn(current, key) || current[key] !== submitted) return current;
      const next = { ...current };
      delete next[key];
      return next;
    });
  }

  async function commitDraft(key: string) {
    if (!Object.hasOwn(drafts, key)) return;
    const draft = drafts[key];
    const label = normalizedLabel(draft);
    if (await save(key, label || null)) clearDraft(key, draft);
  }

  async function addLabel() {
    const key = newKey.trim();
    const label = normalizedLabel(newVal);
    if (!key || !label) return;
    if (allNames.has(key)) {
      setMsg(t("alreadyExists", { key }));
      return;
    }
    if (await save(key, label)) {
      setNewKey((current) => current === newKey ? "" : current);
      setNewVal((current) => current === newVal ? "" : current);
    }
  }

  const discovered = new Set([...Object.keys(toolLabelDefaults(locale)), ...names]);
  const allNames = new Set([...discovered, ...Object.keys(overrides ?? {})]);
  const search = query.trim().toLocaleLowerCase(locale);
  const entries = [...allNames].sort().filter((key) => {
    const label = overrides && Object.hasOwn(overrides, key) ? overrides[key] : defaultToolLabel(key, locale);
    return key.toLocaleLowerCase(locale).includes(search) || label.toLocaleLowerCase(locale).includes(search);
  });

  const description = t.rich("description", { code: (chunks) => <code className="text-muted">{chunks}</code> });

  return (
    <SettingsGroup id="tool-labels" title={t("title")} description={description} subsection>
      <SettingsCard>
        <div className={styles.block}>
          <input
            type="search"
            className="field mb-3 w-full"
            aria-label={t("search")}
            placeholder={t("search")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {loadFailed && (
            <div className="mb-2 text-xs text-muted" role="status">
              {t("loadFailed")}{" "}
              <button type="button" className="underline" onClick={() => {
                setLoadFailed(false);
                setLoadAttempt((attempt) => attempt + 1);
              }}>{t("retry")}</button>
            </div>
          )}
          {catalogFailed && <p className="mb-2 text-xs text-muted">{t("catalogFailed")}</p>}
          <div className="max-h-80 space-y-2 overflow-y-auto pr-1">
            {entries.length === 0 && <p className="py-2 text-xs text-muted">{t("noMatches")}</p>}
            {entries.map((key) => {
              const custom = overrides && Object.hasOwn(overrides, key) ? overrides[key] : undefined;
              const fallback = defaultToolLabel(key, locale);
              const draft = Object.hasOwn(drafts, key) ? drafts[key] : undefined;
              const action = discovered.has(key) ? "reset" : "delete";
              const Icon = action === "reset" ? RotateCcw : Trash2;
              return (
                <div key={key} className="flex items-center gap-2">
                  <code className="w-24 shrink-0 truncate text-xs text-muted sm:w-36" title={key}>{key}</code>
                  <input
                    className="field min-w-0 flex-1 !py-1 text-xs"
                    aria-label={key}
                    placeholder={fallback}
                    value={draft ?? custom ?? fallback}
                    disabled={!overrides}
                    onChange={(e) => {
                      const value = e.target.value;
                      setDrafts((current) => ({ ...current, [key]: value }));
                    }}
                    onBlur={() => void commitDraft(key)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                        void commitDraft(key);
                      }
                    }}
                  />
                  <button
                    type="button"
                    className="shrink-0 rounded p-1 text-faint hover:bg-card2 hover:text-txt disabled:invisible"
                    title={t(action)}
                    aria-label={t(action)}
                    disabled={custom === undefined && draft === undefined}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={async () => {
                      if (await save(key, null)) clearDraft(key, draft);
                    }}
                  >
                    <Icon size={12} aria-hidden />
                  </button>
                </div>
              );
            })}
          </div>

          <div className="mt-4 flex items-center gap-2">
            <input
              className="field !w-24 shrink-0 !py-1 text-xs sm:!w-36"
              placeholder={t("newKeyPlaceholder")}
              aria-label={t("newKeyPlaceholder")}
              value={newKey}
              onChange={(e) => setNewKey(e.target.value)}
            />
            <input
              className="field min-w-0 flex-1 !py-1 text-xs"
              placeholder={t("newValPlaceholder")}
              aria-label={t("newValPlaceholder")}
              value={newVal}
              onChange={(e) => setNewVal(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) void addLabel();
              }}
            />
            <button
              type="button"
              onClick={() => void addLabel()}
              disabled={!overrides || !newKey.trim() || !newVal.trim()}
              className="shrink-0 rounded-lg border border-violet/40 px-2.5 py-1 text-xs text-violet hover:bg-violet/10 disabled:opacity-45"
            >
              {t("add")}
            </button>
          </div>

          {msg && <div role="status" className="mt-3 text-xs text-muted">{msg}</div>}
        </div>
      </SettingsCard>
    </SettingsGroup>
  );
}
