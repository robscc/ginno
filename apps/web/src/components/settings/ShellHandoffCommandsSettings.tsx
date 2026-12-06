"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { SettingsCard, SettingsGroup } from "./GeneralSettingsLayout";
import { getShellHandoffCommands, putShellHandoffCommands, type ShellHandoffCommandError, type ShellHandoffCommands } from "@/lib/api/settings";

type Entry = { cwd: string; command: string };
type Status = "loading" | "loadFailed" | "saving" | "saveFailed" | "saved" | "conflict" | "invalid" | "empty";

const SORTED = (a: Entry, b: Entry) => a.cwd.localeCompare(b.cwd) || a.command.localeCompare(b.command);
const SAME = (a: Entry[], b: Entry[]) => a.length === b.length && [...a].sort(SORTED).every((x, i) => {
  const y = [...b].sort(SORTED)[i]; return x.cwd === y.cwd && x.command === y.command;
});

/** Registered commands are the approval step for "Run in background" on a
 *  running command; nothing can be handed off until it is listed here. */
export function ShellHandoffCommandsSettings() {
  const t = useTranslations("settings.experimental.shellHandoff");
  const [saved, setSaved] = useState<Entry[]>([]);
  const [draft, setDraft] = useState<Entry[]>([]);
  const [revision, setRevision] = useState(0);
  const [status, setStatus] = useState<Status>("loading");
  const [errors, setErrors] = useState<ShellHandoffCommandError[]>([]);
  const [directory, setDirectory] = useState("");
  const [command, setCommand] = useState("");
  const [addError, setAddError] = useState<string | null>(null);

  function accept(value: ShellHandoffCommands) {
    const entries = Object.entries(value.commands).flatMap(([cwd, commands]) => commands.map(text => ({ cwd, command: text })));
    setSaved(entries); setDraft(entries); setRevision(value.revision);
    setErrors([]); setStatus("saved");
  }

  useEffect(() => {
    let active = true;
    void getShellHandoffCommands().then(
      value => { if (active) accept(value); },
      () => { if (active) setStatus("loadFailed"); },
    );
    return () => { active = false; };
  }, []);

  const dirty = !SAME(saved, draft);
  const duplicate = (list: Entry[], cwd: string, text: string, index = -1) =>
    list.some((entry, i) => i !== index && entry.cwd === cwd && entry.command === text);
  const key = (entry: Entry, index: number) => `${index}:${entry.cwd}`;

  function update(index: number, patch: Partial<Entry>) {
    const next = draft.map((entry, i) => i === index ? { ...entry, ...patch } : entry);
    setDraft(next); setStatus("empty"); setErrors([]); setAddError(null);
  }

  function add() {
    const cwd = directory.trim(), text = command.trim();
    if (!cwd || !text) return;
    if (duplicate(draft, cwd, text)) { setAddError(t("duplicate")); return; }
    setDraft([...draft, { cwd, command: text }]); setDirectory(""); setCommand("");
    setStatus("empty"); setErrors([]); setAddError(null);
  }

  async function save() {
    if (status === "saving") return;
    setStatus("saving"); setErrors([]);
    const commands: Record<string, string[]> = {};
    for (const entry of draft) (commands[entry.cwd] ??= []).push(entry.command);
    const result = await putShellHandoffCommands(commands, revision);
    if (result.ok) { accept(result.value); setStatus("saved"); }
    else if (result.status === 422) { setErrors(result.errors); setStatus("invalid"); }
    else setStatus(result.status === 409 ? "conflict" : "saveFailed");
  }

  const busy = status === "saving" || status === "loading";
  return (
    <SettingsGroup id="shell-handoff" title={t("title")} subsection>
      <SettingsCard>
        <p className="px-4 pt-4 text-xs text-muted">{t("description")}</p>
        {status === "loadFailed" || status === "conflict" ? (
          <p role="status" className="px-4 pt-2 text-xs">
            {t(status)}
            <button type="button" disabled={busy} onClick={() => { setStatus("loading"); setAddError(null);
              void getShellHandoffCommands().then(accept, () => setStatus("loadFailed")); }}
              className="ml-2 text-xs text-violet hover:underline">{t("reload")}</button>
          </p>
        ) : null}
        {draft.length === 0 && status !== "loadFailed" ? (
          <p className="px-4 pt-2 text-xs text-faint">{t("none")}</p>
        ) : null}
        <ul className="flex flex-col gap-2 px-4 pt-3" aria-label={t("title")}>
          {draft.map((entry, index) => {
            const invalid = errors.some(error => error.cwd === entry.cwd && error.command === entry.command);
            return (
              <li key={key(entry, index)} className="flex flex-wrap items-center gap-2 text-xs">
                <code className="min-w-0 flex-1 truncate font-mono text-muted" title={entry.cwd}>{entry.cwd}</code>
                <input aria-label={t("commandLabel")} className="field min-w-0 flex-[2] font-mono text-xs" value={entry.command}
                  spellCheck={false} disabled={busy} onChange={event => update(index, { command: event.currentTarget.value })} />
                <button type="button" aria-label={t("remove")} title={t("remove")} disabled={busy}
                  className="rounded border border-line px-2 py-1 text-muted hover:bg-card2 disabled:opacity-50"
                  onClick={() => { setDraft(draft.filter((_, i) => i !== index)); setStatus("empty"); setErrors([]); }}>✕</button>
                {invalid ? <span role="alert" className="basis-full text-red">{t("unsupported", { command: entry.command })}</span> : null}
              </li>
            );
          })}
        </ul>
        <form className="flex flex-wrap items-center gap-2 px-4 py-3 text-xs" onSubmit={event => { event.preventDefault(); add(); }}>
          <input aria-label={t("directoryLabel")} placeholder={t("directoryPlaceholder")} className="field min-w-0 flex-1 font-mono text-xs"
            value={directory} spellCheck={false} onChange={event => { setDirectory(event.currentTarget.value); setAddError(null); }} />
          <input aria-label={t("newCommandLabel")} placeholder={t("commandPlaceholder")} className="field min-w-0 flex-[2] font-mono text-xs"
            value={command} spellCheck={false} onChange={event => { setCommand(event.currentTarget.value); setAddError(null); }} />
          <button type="submit" disabled={busy || !directory.trim() || !command.trim()}
            className="rounded border border-line px-2 py-1 text-txt hover:bg-card2 disabled:opacity-50">{t("add")}</button>
          {addError ? <span role="alert" className="basis-full text-red">{addError}</span> : null}
          {errors.some(error => error.error === "invalid_directory") ? (
            <span role="alert" className="basis-full text-red">{t("missingDirectory")}</span>
          ) : null}
        </form>
        <div className="flex items-center gap-3 px-4 pb-4 text-xs">
          <button type="button" disabled={busy || !dirty} onClick={() => void save()}
            className="rounded bg-violet-600 px-3 py-1.5 font-medium text-white hover:bg-violet-500 disabled:opacity-50">{t("save")}</button>
          <span role="status" className="text-muted">
            {!dirty && status !== "saved" ? t("unsavedNone")
              : status === "saved" ? t("saved") : status === "saveFailed" ? t("saveFailed")
              : status === "invalid" ? t("invalid") : dirty ? t("unsaved") : null}
          </span>
        </div>
      </SettingsCard>
    </SettingsGroup>
  );
}
