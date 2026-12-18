"use client";

// 代聊创建表单（从 DelegatedChat.tsx 拆出，见 feat/delegated-create-ux）。
//
// 布局：主区只放「联系人 / 目标 / 可决定范围 / 截止时间 / 发送方式 / 口吻」；文件授权、
// 回报策略、口吻细节收进「更多设置」折叠区。
// 草稿：按宿主会话维度持久化在 localStorage（createDraft.ts），Esc 关闭、切会话、
// 刷新都能恢复，提交成功后清除。

import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { isDesktop } from "@/lib/desktop";
import { listFolders } from "@/lib/api/workspace";
import {
  authorizeDelegatedContacts, bindDelegatedContact, discoverDelegatedContacts, getDelegatedBindings,
  type CreateDelegatedChat, type DelegatedBinding, type DelegatedBindingConflict, type DelegatedContact,
  type DelegatedHost, type DelegatedMode, type DelegatedProfile,
} from "@/lib/api/delegatedChat";
import { ContactTone } from "./ContactTone";
import { styles } from "./formStyles";
import { bindingKey, clearCreateDraft, selectRecipient, modeBoundary, modeHelpKey, modeLabelKey, readCreateDraft, writeCreateDraft, type CreateDraft } from "./createDraft";
import type { DelegatedSessionState } from "./sessionState";

export const emptyProfile: DelegatedProfile = { name: "", traits: "", samples: "" };
const messageCounts = [1, 2, 3, 4, 5];

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return <label className="grid gap-1 text-xs text-muted">
    <span>{label}{hint && <span className={styles.optional}> · {hint}</span>}</span>{children}
  </label>;
}

/** 单行授权说明：由当前「可决定」范围拼出；范围为空时给兜底文案。 */
export function ModeBoundary({ mode, scope, id }: { mode: DelegatedMode; scope: string; id: string }) {
  const t = useTranslations("delegatedChat");
  const { key, values } = modeBoundary(mode, scope);
  return <p id={id} className={`${styles.plain} text-xs text-muted`} data-mode-boundary={key}>
    {t(key, { ...values, mode: t(modeLabelKey[mode]) })}
  </p>;
}

export function SendingModeField({ mode, requiresConfirmation, supportsFullAuto, scope, disabled, onChange, showRecommended = false }: {
  mode: DelegatedMode; requiresConfirmation: boolean; supportsFullAuto?: boolean; scope?: string; disabled?: boolean;
  onChange: (mode: DelegatedMode) => void; showRecommended?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const explanation = useId();
  const reviewOnly = requiresConfirmation && !supportsFullAuto;
  const shown: DelegatedMode = reviewOnly ? "review" : mode;
  return <div className="grid gap-1" data-testid="sending-mode">
    <Field label={t("mode")}>
      <select className={styles.field} value={shown} disabled={disabled || reviewOnly}
        aria-describedby={explanation}
        onChange={(event) => onChange(event.target.value as DelegatedMode)}>
        <option value="review">{t(modeLabelKey.review)}</option>
        {!requiresConfirmation && <option value="auto">{t(modeLabelKey.auto)}{showRecommended ? ` · ${t("recommended")}` : ""}</option>}
        {supportsFullAuto && <option value="full_auto">{t(modeLabelKey.full_auto)}</option>}
      </select>
    </Field>
    {reviewOnly ? <p id={explanation} className="text-xs text-muted">{t("confirmationRequired")}</p>
      : scope !== undefined ? <ModeBoundary id={explanation} mode={shown} scope={scope} />
      : <p id={explanation} className="text-xs text-muted">{t(modeHelpKey[shown])}</p>}
  </div>;
}

export function ProfileFields({ profile, onChange }: { profile: DelegatedProfile; onChange: (value: DelegatedProfile) => void }) {
  const t = useTranslations("delegatedChat");
  return <>
    <Field label={t("profileName")}><input className={styles.field} value={profile.name}
      onChange={(event) => onChange({ ...profile, name: event.target.value })} /></Field>
    <Field label={t("traits")}><textarea className={styles.field} rows={2} value={profile.traits}
      onChange={(event) => onChange({ ...profile, traits: event.target.value })} /></Field>
    <Field label={t("samples")}><textarea className={styles.field} rows={3} value={profile.samples}
      onChange={(event) => onChange({ ...profile, samples: event.target.value })} /></Field>
    <Field label={t("messageCount")}><select className={styles.field} value={profile.message_count ?? 1}
      onChange={(event) => onChange({ ...profile, message_count: Number(event.target.value) })}>
      {messageCounts.map((count) => <option key={count} value={count}>{t("upToMessages", { count })}</option>)}
    </select></Field>
  </>;
}

const voicePresets = { snippets: 3, direct: 1, warm: 2, formal: 1 } as const;
const voicePresetIds = Object.keys(voicePresets) as (keyof typeof voicePresets)[];

/** 「口吻」下拉：预设 + 自定义；名称/样例/条数在「更多设置」里。 */
export function VoicePreset({ profile, onChange, label }: { profile: DelegatedProfile; onChange: (value: DelegatedProfile) => void; label?: string }) {
  const t = useTranslations("delegatedChat");
  const preset = voicePresetIds.find((id) => t(`voicePresets.${id}.name`) === profile.name);
  return <div className="grid gap-1">
    <Field label={label ?? t("voicePreset")}><select className={styles.field} data-testid="voice" value={preset ?? ""} onChange={(event) => {
      const id = voicePresetIds.find((key) => key === event.target.value);
      onChange(id ? { name: t(`voicePresets.${id}.name`), traits: t(`voicePresets.${id}.traits`),
        samples: t(`voicePresets.${id}.sample`), message_count: voicePresets[id] } : emptyProfile);
    }}>
      <option value="">{t("customVoice")}</option>
      {voicePresetIds.map((id) => <option key={id} value={id}>{t(`voicePresets.${id}.name`)}</option>)}
    </select></Field>
    {preset && <p className={`${styles.plain} text-xs text-muted`}>{t(`voicePresets.${preset}.sample`)}</p>}
  </div>;
}

export function BindingHelp({ failed, retry }: { failed: boolean; retry: () => void }) {
  const t = useTranslations("delegatedChat");
  const [config, setConfig] = useState<string>();
  const [copyStatus, setCopyStatus] = useState("");
  useEffect(() => {
    let active = true;
    void listFolders().then(({ runtime_home }) => {
      if (active && runtime_home) setConfig(`${runtime_home.replace(/[/\\]$/, "")}/delegated-chat-shims.json`);
    }).catch(() => {});
    return () => { active = false; };
  }, []);
  return <div className={`${styles.card} grid gap-2 text-sm`}>
    <p className="font-medium text-txt">{t(failed ? "bindingFailed" : "noBindings")}</p>
    <p className="text-muted">{t("setup", { path: config ?? "$GINNO_HOME/delegated-chat-shims.json" })}</p>
    <pre className={`${styles.plain} rounded bg-card2 p-2 text-xs text-muted`}>{'{"instances":[{"instance_id":"local","command":"/absolute/path/to/shim","args":[]}]}'}</pre>
    <div className={styles.actions}>
      {config && <button type="button" className={styles.button} onClick={async () => {
        try { await navigator.clipboard.writeText(config); setCopyStatus(t("copied")); }
        catch { setCopyStatus(t("copyFailed")); }
      }}>{t("copyConfigPath")}</button>}
      <button type="button" className={styles.primary} onClick={retry}>{t("retryBindings")}</button>
    </div>
    {copyStatus && <p role="status" className="text-xs text-muted">{copyStatus}</p>}
  </div>;
}

export function ContactDiscovery({ host, onSelect, binding, setBinding, disabled }: {
  host: DelegatedHost; onSelect: (binding: DelegatedBinding) => void; disabled: boolean;
  binding: boolean; setBinding: (busy: boolean) => void;
}) {
  const t = useTranslations("delegatedChat");
  const [text, setText] = useState("");
  const [results, setResults] = useState<DelegatedContact[] | "loading" | null>(null);
  const [authorizing, setAuthorizing] = useState(false);
  const [authorizationTarget, setAuthorizationTarget] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const request = useRef<AbortController | null>(null);
  const lastQuery = useRef("");
  useEffect(() => () => request.current?.abort(), []);
  const busy = binding || authorizing || disabled;

  function showContactError(error: unknown, fallback: "contactSearchFailed" | "recentContactsFailed" | "contactBindFailed") {
    const failure = error as { ginnoStatus?: number; cause?: { code?: string; instance_id?: string } } | undefined;
    if (failure?.ginnoStatus === 401) {
      setMessage(t("contactAuthRequired"));
      if (failure.cause?.code === "CONTACT_AUTH_REQUIRED" && typeof failure.cause.instance_id === "string") {
        setAuthorizationTarget(failure.cause.instance_id);
      }
      return;
    }
    if (failure?.cause?.code === "CONTACT_NETWORK_UNAVAILABLE") {
      setMessage(t("contactNetworkUnavailable"));
      return;
    }
    switch (failure?.ginnoStatus) {
      case 409:
        setMessage(t("contactSelectionExpired"));
        break;
      case 422:
        setMessage(t(fallback === "contactBindFailed" ? "contactUnverified" : fallback));
        break;
      case 504:
        setMessage(t(fallback === "contactBindFailed" ? "contactBindTimeout" : "contactSearchTimeout"));
        break;
      default:
        setMessage(t(fallback));
    }
  }

  async function search(query: string) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    lastQuery.current = query;
    setResults("loading");
    setMessage("");
    setAuthorizationTarget(null);
    try {
      const contacts = await discoverDelegatedContacts(host, query, controller.signal);
      if (!controller.signal.aborted) setResults(contacts);
    } catch (error) {
      if (!controller.signal.aborted) {
        setResults(null);
        showContactError(error, query ? "contactSearchFailed" : "recentContactsFailed");
      }
    }
  }

  async function authorize() {
    if (!authorizationTarget || busy) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setAuthorizing(true);
    setMessage("");
    try {
      await authorizeDelegatedContacts(host, authorizationTarget, controller.signal);
    } catch {
      if (!controller.signal.aborted) setMessage(t("contactAuthOpeningFailed"));
      return;
    } finally {
      if (!controller.signal.aborted) setAuthorizing(false);
    }
    if (!controller.signal.aborted) await search(lastQuery.current);
  }

  async function choose(contact: DelegatedContact) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBinding(true);
    setMessage("");
    setAuthorizationTarget(null);
    try {
      const verified = await bindDelegatedContact(host, contact, controller.signal);
      if (!controller.signal.aborted) { onSelect(verified); setResults(null); }
    } catch (error) {
      if (!controller.signal.aborted) {
        showContactError(error, "contactBindFailed");
      }
    } finally {
      if (!controller.signal.aborted) setBinding(false);
    }
  }

  return <div className="grid gap-2">
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" className={styles.button} disabled={busy}
        onClick={() => void search("")}>{t("recentContacts")}</button>
      <input type="search" className={`${styles.field} min-w-32 flex-[1_1_9rem]`} aria-label={t("contactQuery")}
        placeholder={t("contactQuery")} maxLength={80} value={text} disabled={busy}
        onChange={(event) => { request.current?.abort(); setText(event.target.value); setResults(null); setMessage(""); setAuthorizationTarget(null); }}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
          event.preventDefault();
          if (text.trim()) void search(text.trim());
        }} />
      <button type="button" className={styles.button} disabled={busy || !text.trim()}
        onClick={() => void search(text.trim())}>{t("searchContacts")}</button>
    </div>
    {authorizing && <p role="status" className="text-xs text-muted">{t("contactAuthPending")}</p>}
    {binding && <p role="status" className="text-xs text-muted">{t("verifyingContact")}</p>}
    {results === "loading" && <p role="status" className="text-xs text-muted">{t("bindingsLoading")}</p>}
    {Array.isArray(results) && results.some((entry) => entry.cached) &&
      <p role="status" className="text-xs text-muted">{t("cachedRecentContacts")}</p>}
    {Array.isArray(results) && (results.length ?
      <ul aria-label={t("contactResults")} className="grid max-h-56 gap-1 overflow-auto rounded-md border border-line p-1">
        {results.map((contact) => <li key={JSON.stringify([contact.instance_id, contact.contact_ref])}>
          <button type="button" className={`${styles.button} block w-full text-left`} disabled={busy}
            onClick={() => void choose(contact)}>
            <span className={`${styles.plain} block font-medium text-txt`}>{contact.peer_label}</span>
            <span className={`${styles.plain} block text-muted`}>{[contact.account_label, contact.detail].filter(Boolean).join(" · ")}</span>
          </button>
        </li>)}
      </ul> : <p role="status" className="text-xs text-muted">{t("noContactResults")}</p>)}
    {message && <p role="alert" className="text-xs text-red">{message}</p>}
    {authorizationTarget && !authorizing && <div><button type="button" className={styles.primary} disabled={busy}
      onClick={() => void authorize()}>{t("contactAuthorize")}</button></div>}
  </div>;
}

export function CreateForm({ client, pending, bindingConflict, onCreated }: {
  client: DelegatedSessionState; pending: boolean; bindingConflict?: DelegatedBindingConflict; onCreated: (id: string) => void;
}) {
  const t = useTranslations("delegatedChat");
  const [directory, setDirectory] = useState<Awaited<ReturnType<typeof getDelegatedBindings>> | "loading" | "error">("loading");
  const [attempt, setAttempt] = useState(0);
  const [draft, setDraft] = useState<CreateDraft>(() => readCreateDraft(client.host));
  const [moreOpen, setMoreOpen] = useState(() => readCreateDraft(client.host).moreOpen);
  // Per-form consent never enters the saved draft.
  const [linkage, setLinkage] = useState(false);
  const [attempted, setAttempted] = useState<CreateDelegatedChat | null>(null);
  const [error, setError] = useState("");
  const [verifying, setVerifying] = useState(false);
  // 文件对话框可跨越 A → B → A，不能只比较返回时的联系人。
  const selectionVersion = useRef(0);
  const alive = useRef(false);
  const deadlineInput = useRef<HTMLInputElement>(null);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    void getDelegatedBindings(controller.signal).then((value) => {
      if (!controller.signal.aborted) setDirectory(value);
    }).catch(() => { if (!controller.signal.aborted) setDirectory("error"); });
    return () => controller.abort();
  }, [attempt]);
  // 草稿持久化：字段变化即写入（空草稿自动清键）；「更多设置」展开态单独合并进同一份。
  useEffect(() => { writeCreateDraft(client.host, { ...draft, moreOpen }); }, [client.host, draft, moreOpen]);

  const bindings = typeof directory === "string" ? [] : directory.bindings;
  const binding = bindings.find((entry) => bindingKey(entry) === draft.selected);
  const requiresConfirmation = binding?.capabilities?.requires_confirmation === true;
  const canReadCalendar = binding?.capabilities?.calendar_read === true;
  const supportsFullAuto = binding?.capabilities?.auto_start_cursor === true;
  const { goal, scope, deadline, resources, path, mode, enableFeedback, feedback, profile } = draft;
  const conflict = attempted && bindingKey(attempted) === draft.selected ? bindingConflict : undefined;
  const replaceToken = conflict?.replace_token;
  const fullAuto = mode === "full_auto" && supportsFullAuto;
  const sendingMode: DelegatedMode = fullAuto ? "full_auto" : mode === "auto" && !requiresConfirmation ? "auto" : "review";
  const deadlineRequired = mode === "full_auto" && supportsFullAuto;
  const update = (change: Partial<CreateDraft>) => setDraft((old) => ({ ...old, ...change }));
  const select = (selected: string) => {
    if (selected === draft.selected) return;
    selectionVersion.current++;
    setLinkage(false);
    setDraft((old) => selectRecipient(old, selected));
    setAttempted(null);
    setError("");
    client.clearError();
  };
  const chooseBinding = (entry: DelegatedBinding) => {
    select(bindingKey(entry));
    setDirectory((current) => typeof current === "string" ? current : {
      ...current, bindings: [...current.bindings.filter((previous) => bindingKey(previous) !== bindingKey(entry)), entry],
    });
  };
  const addResources = (paths: string[]) => setDraft((old) => ({
    ...old, resources: Array.from(new Set([...old.resources, ...paths])),
  }));

  async function submit(data: CreateDelegatedChat) {
    setAttempted(data);
    const created = await client.create(data);
    if (alive.current && created) {
      setLinkage(false);
      clearCreateDraft(client.host);
      onCreated(created.id);
    }
  }

  function create(event: FormEvent) {
    event.preventDefault();
    if (!binding || verifying || conflict || pending || path.trim()) return;
    if (!goal.trim() || !scope.trim()) { setError(t("requiredFields")); return; }
    const date = deadline ? new Date(deadline) : null;
    if (fullAuto && !date) {
      // 全权代聊的截止时间是硬性授权边界：沿用表单校验的呈现方式（role=alert + 聚焦到字段）。
      setError(t("automaticDeadlineRequired"));
      deadlineInput.current?.focus();
      return;
    }
    if (date && !(date.getTime() > Date.now())) { setError(t("invalidDeadline")); return; }
    setError("");
    void submit({
      instance_id: binding.instance_id, binding_ref: binding.binding_ref, goal: goal.trim(), scope: scope.trim(),
      ...(linkage ? { close_linkage: true } : {}),
      mode: sendingMode, resources, ...(date ? { expires_at: date.toISOString() } : {}),
      ...(fullAuto || enableFeedback ? { feedback: { ...feedback, calendar_read: canReadCalendar && feedback.calendar_read } } : {}),
      ...(profile.message_count || [profile.name, profile.traits, profile.samples].some((part) => part.trim()) ? { profile } : {}),
    });
  }

  if (directory === "loading") return <p role="status" className="text-sm text-muted">{t("bindingsLoading")}</p>;
  if (directory === "error" || (!bindings.length && !directory.canDiscover)) return <BindingHelp failed={directory === "error"} retry={() => {
    setDirectory("loading");
    setAttempt((count) => count + 1);
  }} />;

  const canSubmit = Boolean(binding) && Boolean(goal.trim()) && Boolean(scope.trim()) && !path.trim() && !verifying && !conflict && !pending;

  return <form className={styles.form} onSubmit={(event) => void create(event)} data-testid="delegated-create-form" noValidate>
    <fieldset className="grid min-w-0 gap-3" disabled={pending || !!conflict}>
      <Field label={t("binding")}><select className={styles.field} value={draft.selected} required disabled={verifying}
        onChange={(event) => select(event.target.value)}>
        <option value="">{t("chooseBinding")}</option>
        {bindings.map((entry) => <option key={bindingKey(entry)} value={bindingKey(entry)}>
          {t("bindingOption", { peer: entry.peer_label, account: entry.account_label, instance: entry.instance_id })}
          {bindings.some((other) => other !== entry && other.instance_id === entry.instance_id &&
            other.peer_label === entry.peer_label && other.account_label === entry.account_label) ? ` · ${entry.binding_ref}` : ""}
        </option>)}
      </select></Field>
      {directory.canDiscover && <ContactDiscovery host={client.host} onSelect={chooseBinding}
        binding={verifying} setBinding={setVerifying} disabled={pending} />}
      <Field label={t("goal")}><textarea className={styles.field} rows={2} required value={goal}
        onChange={(event) => update({ goal: event.target.value })} /></Field>
      <Field label={t("scope")}><textarea className={styles.field} rows={2} required value={scope}
        onChange={(event) => update({ scope: event.target.value })} /></Field>
      <Field label={t("deadline")} hint={fullAuto ? t("deadlineRequired") : t("deadlineOptional")}>
        <input ref={deadlineInput} className={styles.field} type="datetime-local" required={fullAuto} aria-required={fullAuto}
          aria-invalid={fullAuto && !deadline && error === t("automaticDeadlineRequired")} value={deadline} data-testid="deadline"
          onChange={(event) => update({ deadline: event.target.value })} />
      </Field>
      <SendingModeField mode={sendingMode} requiresConfirmation={requiresConfirmation} supportsFullAuto={supportsFullAuto} scope={scope}
        disabled={pending} showRecommended onChange={(next) => update({ mode: next })} />
      {fullAuto && <p className="text-xs text-muted">{t("automaticHelp")}</p>}
      <VoicePreset profile={profile} onChange={(next) => update({ profile: next })} label={t("toneThisTime")} />
      {binding && !verifying && <ContactTone binding={binding} />}
      {error && <p role="alert" className="text-sm text-red">{error}</p>}
      {!conflict && <div className={styles.footer}>
        <button type="submit" className={styles.primary} disabled={!canSubmit} data-testid="create-submit">
          {t(fullAuto ? "reviewAutomatic" : "generateFirst")}
        </button>
      </div>}
    </fieldset>
    {/* 更多设置：文件授权 / 回报策略 / 口吻细节。默认折叠；展开态随草稿保存。 */}
    <details className={`${styles.card} mt-3`} data-testid="more-settings" open={moreOpen}
      onToggle={(event) => setMoreOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-sm text-txt">{t("moreSettings")}</summary>
      <div className="mt-3 grid gap-3">
        <div className={`${styles.card} grid gap-1 text-xs`}>
          <label className="flex items-center gap-2 text-txt max-sm:min-h-11">
            <input type="checkbox" checked={linkage} disabled={!binding || pending || verifying}
              onChange={(event) => {
                setLinkage(event.target.checked);
                setAttempted(null);
                client.clearError();
              }} />{t("linkage.enable")}
          </label>
          <p className="text-muted">{t("linkage.consent")}</p>
          <p className="text-muted">{t("linkage.reminder")}</p>
        </div>
        <fieldset className="grid gap-2">
          <legend className="px-1 text-xs text-muted">{t("resources")}</legend>
          <p className="text-xs text-muted">{t("resourcesHint")}</p>
          {resources.map((item) => <div key={item} className={`${styles.actions} justify-between`}>
            <span className={`${styles.plain} text-xs text-txt`}>{item}</span>
            <button type="button" className={styles.button} aria-label={t("removePath", { path: item })}
              onClick={() => update({ resources: resources.filter((value) => value !== item) })}>{t("remove")}</button>
          </div>)}
          <Field label={t("filePath")}><input className={styles.field} value={path} onChange={(event) => update({ path: event.target.value })} /></Field>
          <div className={styles.actions}>
            <button type="button" className={styles.button} disabled={!path.trim()} onClick={() => {
              addResources([path.trim()]); update({ path: "" });
            }}>{t("addPath")}</button>
            {isDesktop() && <button type="button" className={styles.button} onClick={async () => {
              const version = selectionVersion.current;
              const current = () => alive.current && version === selectionVersion.current;
              try {
                const { open } = await import("@tauri-apps/plugin-dialog");
                const files = await open({ multiple: true, directory: false });
                if (current() && files) addResources(Array.isArray(files) ? files : [files]);
              } catch { if (current()) setError(t("filePickerFailed")); }
            }}>{t("pickFiles")}</button>}
          </div>
        </fieldset>
        <fieldset className={`${styles.card} grid gap-2 text-xs text-txt`}>
          <legend className="px-1 text-xs text-muted">{t("feedback.title")}</legend>
          <p className="text-muted">{t("feedback.finalIncluded")}</p>
          {!fullAuto && <label className="flex items-center gap-2"><input type="checkbox" checked={enableFeedback}
            onChange={(event) => update({ enableFeedback: event.target.checked })} />{t("feedback.enable")}</label>}
          {(fullAuto || enableFeedback) && <>
            <Field label={t("feedback.policy")}><select className={styles.field} value={feedback.report}
              onChange={(event) => update({ feedback: { ...feedback, report: event.target.value === "decisions" ? "decisions" : "all" } })}>
              <option value="all">{t("feedback.all")}</option><option value="decisions">{t("feedback.decisions")}</option>
            </select></Field>
            {canReadCalendar && <label className="flex items-center gap-2"><input type="checkbox" checked={feedback.calendar_read}
              onChange={(event) => update({ feedback: { ...feedback, calendar_read: event.target.checked } })} />{t("feedback.allowCalendar")}</label>}
            <label className="flex items-center gap-2"><input type="checkbox" checked={feedback.adjust_plan}
              onChange={(event) => update({ feedback: { ...feedback, adjust_plan: event.target.checked } })} />{t("feedback.allowPlan")}</label>
          </>}
        </fieldset>
        <ProfileFields profile={profile} onChange={(next) => update({ profile: next })} />
      </div>
    </details>
    {attempted && conflict && <section className={`${styles.card} mt-3 grid gap-2 text-sm`} aria-label={t("bindingInUse")}>
      <p className="text-txt" role="alert">{t(conflict.same_session ? "bindingInThisSession" : "bindingInOtherSession",
        { peer: binding?.peer_label ?? "" })}</p>
      <p className="text-xs text-muted">{t(replaceToken ? "rebindHelp" : "rebindReceiptPending")}</p>
      <div className={styles.actions}>
        {replaceToken && <button type="button" className={styles.primary} disabled={pending}
          onClick={() => void submit({ ...attempted, replace_token: replaceToken })}>{t("confirmRebind")}</button>}
        <button type="button" className={styles.button} disabled={pending} onClick={() => { setAttempted(null); client.clearError(); }}>{t("cancelEdit")}</button>
      </div>
    </section>}
  </form>;
}
