"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import {
  authorizeDelegatedPlugin, connectionStages, delegatedErrorCode, saveDelegatedPlugin, testDelegatedPlugin,
  type ConnectorMode, type DelegatedConnectionTest, type DelegatedPlugin,
} from "@/lib/api/delegatedConnectors";
import { DelegatedStages, useDelegatedErrorText } from "./DelegatedInstallDialog";
import { action, connectorDraft, connectorPayload, inputClass, inset, missingConnectorFields, primary } from "./delegatedPresentation";

export type ConnectorActivity = {
  kind: "testPassed" | "testFailed" | "saved";
  mode?: ConnectorMode;
  error?: string | null;
};

type Operation = "test" | "save" | "reload";
export type ConnectorOperation = Operation | "authorize";

export function DelegatedPluginSettings({ initial, hidden, busy, onBusy, onSaved, onActivity, reload }: {
  initial: DelegatedPlugin;
  hidden: boolean;
  busy: ConnectorOperation | null;
  onBusy: (operation: ConnectorOperation | null) => void;
  onSaved: (plugin: DelegatedPlugin) => void;
  onActivity: (entry: ConnectorActivity) => void;
  reload: () => Promise<DelegatedPlugin[]>;
}) {
  const t = useTranslations("conn.delegated");
  const errorText = useDelegatedErrorText();
  const [plugin, setPlugin] = useState(initial);
  const [draft, setDraft] = useState(() => connectorDraft(initial));
  const [invalid, setInvalid] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<DelegatedConnectionTest | null>(null);
  const [notice, setNotice] = useState<"saved" | "reloaded" | null>(null);
  const fields = useRef<Record<string, HTMLInputElement | null>>({});
  const stale = error === "STALE_CONFIG";
  const [reloadFailed, setReloadFailed] = useState(false);
  const modes: ConnectorMode[] = plugin.manifest.auto_reply ? ["review", "auto"] : ["review"];
  const discovery = plugin.manifest.contact_discovery;

  const feedback = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (notice === "reloaded") feedback.current?.focus();
  }, [notice]);

  function clearFeedback() {
    setResult(null);
    setNotice(null);
    if (!stale) setError(null);
  }

  async function apply(operation: Operation) {
    if (busy || (stale && operation !== "reload")) return;
    if (operation === "reload") {
      onBusy(operation);
      setReloadFailed(false);
      try {
        const latest = (await reload()).find(({ manifest }) => manifest.id === plugin.manifest.id);
        if (!latest) throw new Error("Missing plugin");
        setPlugin(latest);
        setDraft(connectorDraft(latest));
        setInvalid([]);
        setError(null);
        setNotice("reloaded");
      } catch {
        setReloadFailed(true);
      } finally {
        onBusy(null);
      }
      return;
    }
    const missing = missingConnectorFields(plugin, draft);
    setInvalid(missing);
    if (missing.length) {
      fields.current[missing[0]]?.focus();
      return;
    }
    clearFeedback();
    const id = plugin.manifest.id;
    const payload = connectorPayload(plugin, draft);
    onBusy(operation);
    try {
      if (operation === "test") {
        let tested = await testDelegatedPlugin(id, payload);
        if (tested.error === "LOCAL_LOGIN_REQUIRED") {
          onBusy("authorize");
          const authorized = await authorizeDelegatedPlugin(id, payload);
          setDraft((current) => ({ ...current, inputs: { ...current.inputs, ...authorized.resolved_values } }));
          tested = authorized.connection;
        }
        setResult(tested);
        onActivity({ kind: tested.ok ? "testPassed" : "testFailed", error: tested.error });
      } else {
        const saved = await saveDelegatedPlugin(id, payload);
        setPlugin(saved);
        setDraft(connectorDraft(saved));
        onSaved(saved);
        onActivity({ kind: "saved", mode: saved.mode });
        setNotice("saved");
      }
    } catch (cause) {
      const code = delegatedErrorCode(cause) ?? "REQUEST_FAILED";
      setError(code);
      if (operation === "test") onActivity({ kind: "testFailed", error: code });
    } finally {
      onBusy(null);
    }
  }

  function save(event: FormEvent) {
    event.preventDefault();
    void apply("save");
  }

  return <section hidden={hidden} className={inset}>
    <h3 className="text-xs font-medium">{t(discovery ? "accountSettings" : "accountAndBinding")}</h3>
    <form className="space-y-3" noValidate onSubmit={save}>
      {!!plugin.manifest.fields.length && <p className="text-xs text-muted">{t(discovery ? "discoveryFieldsHint" : "fieldsHint")}</p>}
      <fieldset className="min-w-0 space-y-3" disabled={!!busy}>
        {plugin.manifest.fields.map((field) => {
          const id = `delegated-field-${field.id}`;
          const saved = field.secret && plugin.secret_fields_set.includes(field.id);
          const cleared = draft.cleared.includes(field.id);
          const missing = invalid.includes(field.id);
          return <div className="min-w-0 space-y-1" key={id}>
            <label htmlFor={id} className="block text-xs [overflow-wrap:anywhere]">
              {field.label}{!field.required && <span className="ml-2 text-xs text-muted">{t("optional")}</span>}
            </label>
            <input id={id} ref={(node) => { fields.current[field.id] = node; }}
              className={inputClass} type={field.secret ? "password" : "text"}
              autoComplete={field.secret ? "new-password" : "off"} spellCheck={false} maxLength={4096}
              required={field.required && !saved} aria-required={field.required || undefined}
              aria-invalid={missing || undefined} disabled={cleared}
              aria-describedby={[saved ? `${id}-saved` : "", missing ? `${id}-error` : "",
                field.auto_fill ? `${id}-auto` : ""].filter(Boolean).join(" ") || undefined}
              value={draft.inputs[field.id] ?? ""} onChange={(event) => {
                const value = event.target.value;
                setDraft((current) => ({ ...current, inputs: { ...current.inputs, [field.id]: value } }));
                setInvalid((current) => current.filter((key) => key !== field.id));
                clearFeedback();
              }} />
            {field.auto_fill && <p id={`${id}-auto`} className="text-xs text-muted">{t("autoFillAccount")}</p>}
            {saved && <p id={`${id}-saved`} className="text-xs text-muted">{t(cleared ? "secretWillClear" : "secretSaved")}</p>}
            {saved && !field.required && <label className="flex min-h-7 items-center gap-2 text-xs">
              <input type="checkbox" checked={cleared} onChange={(event) => {
                const checked = event.target.checked;
                setDraft((current) => ({ ...current, cleared: checked
                  ? [...current.cleared, field.id] : current.cleared.filter((key) => key !== field.id) }));
                clearFeedback();
              }} /> {t("clearSecret")}
            </label>}
            {missing && <p id={`${id}-error`} role="alert" className="text-xs text-red">{t("required")}</p>}
          </div>;
        })}
      </fieldset>
      <fieldset className="min-w-0" disabled={!!busy}>
        <legend className="mb-1 text-xs font-medium">{t("sendMode")}</legend>
        {modes.map((mode) => <label key={mode} className="flex min-h-7 items-center gap-2 text-xs">
          <input type="radio" name="delegated-send-mode" checked={draft.mode === mode} value={mode}
            onChange={() => { setDraft((current) => ({ ...current, mode })); clearFeedback(); }} />
          {t(`mode.${mode}`)}
        </label>)}
      </fieldset>
      <div className="flex flex-wrap justify-end gap-2">
        <button className={action} type="button" aria-disabled={!!busy || stale} onClick={() => void apply("test")}>{t("test")}</button>
        <button className={primary} type="submit" aria-disabled={!!busy || stale}>{t("save")}</button>
      </div>
      {result && <DelegatedStages order={connectionStages} stages={result.stages} label={t("testResults")}
        stageLabels={discovery ? { account_binding: t("stage.account"), history_read: t("stage.recent_contacts") } : undefined} />}
      <p ref={feedback} tabIndex={-1} role="status" className="text-xs text-muted empty:hidden">
        {busy ? t(`busy.${busy}`) : notice ? t(`notice.${notice}`) : result?.ok ? t("activity.testPassed") : ""}
      </p>
      {(error || (result && !result.ok)) && <p role="alert" className="text-xs text-red">{errorText(error ?? result?.error ?? null)}</p>}
      {stale && <button className={action} type="button" aria-disabled={!!busy} onClick={() => void apply("reload")}>{t("reload")}</button>}
      {stale && reloadFailed && <p role="alert" className="text-xs text-red">{t("reloadFailed")}</p>}
    </form>
  </section>;
}
