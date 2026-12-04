"use client";

import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft, MessagesSquare } from "lucide-react";
import { isDesktop } from "@/lib/desktop";
import { listFolders } from "@/lib/api/workspace";
import {
  bindDelegatedContact, discoverDelegatedContacts, getDelegatedBindings, trialDelegatedChat,
  type DelegatedAction, type DelegatedBinding, type DelegatedContact, type DelegatedHost, type DelegatedMode,
  type DelegatedProfile, type DelegatedSnapshot,
} from "@/lib/api/delegatedChat";
import { exactDraftAction, type DelegatedSessionState } from "./sessionState";
import type { useDelegatedChat } from "./useDelegatedChat";
import { DelegatedTimeline } from "./DelegatedTimeline";
import styles from "./delegated.module.css";

const button = "max-sm:min-h-11 rounded-md border border-line2 px-2.5 py-1.5 text-xs text-txt hover:bg-hover disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet";
const primary = `${button} border-violet text-violet`;
const field = "min-w-0 w-full rounded-md border border-line2 bg-bg px-2.5 py-1.5 text-sm text-txt focus:outline-none focus:border-violet";
const card = "rounded-lg border border-line bg-card p-3";
const actions = "flex flex-wrap items-center gap-2";
const plain = "select-text whitespace-pre-wrap break-words [overflow-wrap:anywhere]";
const emptyProfile: DelegatedProfile = { name: "", traits: "", samples: "" };

type Surface = ReturnType<typeof useDelegatedChat>;
type Submit = (command: DelegatedAction) => Promise<DelegatedSnapshot | undefined> | undefined;

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="grid gap-1 text-xs text-muted"><span>{label}</span>{children}</label>;
}

function SendingModeField({ mode, requiresConfirmation, disabled, onChange }: {
  mode: DelegatedMode; requiresConfirmation: boolean; disabled?: boolean; onChange: (mode: DelegatedMode) => void;
}) {
  const t = useTranslations("delegatedChat");
  const explanation = useId();
  return <div className="grid gap-1">
    <Field label={t("mode")}>
      <select className={field} value={requiresConfirmation ? "review" : mode} disabled={disabled || requiresConfirmation}
        aria-describedby={requiresConfirmation ? explanation : undefined}
        onChange={(event) => onChange(event.target.value as DelegatedMode)}>
        <option value="review">{t("review")}</option>
        {!requiresConfirmation && <option value="auto">{t("auto")}</option>}
      </select>
    </Field>
    {requiresConfirmation && <p id={explanation} className="text-xs text-muted">{t("confirmationRequired")}</p>}
  </div>;
}

function Status({ snapshot }: { snapshot: DelegatedSnapshot }) {
  const t = useTranslations("delegatedChat");
  const reason = snapshot.wait_reason;
  const wait = (snapshot.phase === "review" || snapshot.phase === "settling") &&
    (reason === "typing" || reason === "silence" || reason === "receipt") ? reason : null;
  return <span className="rounded bg-card2 px-1.5 py-0.5 text-xs text-muted" role="status">
    {wait ? t(`wait.${wait}`) : t(`phase.${snapshot.phase}`)}
  </span>;
}

export function DelegatedLauncher({ surface }: { surface: Surface }) {
  const t = useTranslations("delegatedChat");
  if (!surface.client) return null;
  return <button type="button" className={`${button} mb-2 inline-flex items-center gap-1.5`}
    onClick={(event) => surface.open("create", event.currentTarget)}>
    <MessagesSquare aria-hidden className="h-3.5 w-3.5" />{t("launch")}
  </button>;
}

export function DelegatedCards({ surface }: { surface: Surface }) {
  const t = useTranslations("delegatedChat");
  if (!surface.state.mandates.length) return null;
  return <section className="my-3 grid gap-2" aria-label={t("mandates")}>
    {surface.state.mandates.map((snapshot) => <article className={card} key={snapshot.id}>
      <div className={`${actions} justify-between`}>
        <div className={actions}>
          <span className="text-sm font-medium text-txt">{snapshot.peer_label}</span>
          <Status snapshot={snapshot} />
        </div>
        <button type="button" className={button} onClick={(event) => surface.open({ id: snapshot.id }, event.currentTarget)}>
          {snapshot.pending_delivery ? t("verifyDelivery") : snapshot.question ? t("answer") : snapshot.draft && !snapshot.draft.approved ? t("viewDraft") : t("listen")}
        </button>
      </div>
      <p className={`${plain} mt-2 text-xs text-muted`}>{snapshot.goal}</p>
      {surface.state.invalidated.has(snapshot.id) && <p className="mt-1 text-xs text-muted">{t("previousDraftInvalidated")}</p>}
      {snapshot.summary && <p className={`${plain} mt-2 text-sm text-txt`}>{snapshot.summary}</p>}
      {snapshot.question && <p className={`${plain} mt-2 text-sm text-violet`}>{snapshot.question}</p>}
      {snapshot.draft && !snapshot.draft.approved && ["ready", "review", "settling"].includes(snapshot.phase) &&
        <div className="mt-2 grid gap-1">
          <p className="text-xs text-muted">{t("to", { peer: snapshot.peer_label, account: snapshot.account_label })}</p>
          <p className={`${plain} rounded bg-card2 p-2 text-sm text-txt`}>{snapshot.draft.text}</p>
        </div>}
    </article>)}
  </section>;
}

function ProfileFields({ profile, onChange }: { profile: DelegatedProfile; onChange: (value: DelegatedProfile) => void }) {
  const t = useTranslations("delegatedChat");
  return <>
    <Field label={t("profileName")}><input className={field} value={profile.name}
      onChange={(event) => onChange({ ...profile, name: event.target.value })} /></Field>
    <Field label={t("traits")}><textarea className={field} rows={2} value={profile.traits}
      onChange={(event) => onChange({ ...profile, traits: event.target.value })} /></Field>
    <Field label={t("samples")}><textarea className={field} rows={3} value={profile.samples}
      onChange={(event) => onChange({ ...profile, samples: event.target.value })} /></Field>
  </>;
}

function BindingHelp({ failed, retry }: { failed: boolean; retry: () => void }) {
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
  return <div className={`${card} grid gap-2 text-sm`}>
    <p className="font-medium text-txt">{t(failed ? "bindingFailed" : "noBindings")}</p>
    <p className="text-muted">{t("setup", { path: config ?? "$GINNO_HOME/delegated-chat-shims.json" })}</p>
    <pre className={`${plain} rounded bg-card2 p-2 text-xs text-muted`}>{'{"instances":[{"instance_id":"local","command":"/absolute/path/to/shim","args":[]}]}'}</pre>
    <div className={actions}>
      {config && <button type="button" className={button} onClick={async () => {
        try { await navigator.clipboard.writeText(config); setCopyStatus(t("copied")); }
        catch { setCopyStatus(t("copyFailed")); }
      }}>{t("copyConfigPath")}</button>}
      <button type="button" className={primary} onClick={retry}>{t("retryBindings")}</button>
    </div>
    {copyStatus && <p role="status" className="text-xs text-muted">{copyStatus}</p>}
  </div>;
}

function ContactDiscovery({ host, onSelect, disabled }: {
  host: DelegatedHost; onSelect: (binding?: DelegatedBinding) => void; disabled: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const [text, setText] = useState("");
  const [results, setResults] = useState<DelegatedContact[] | "loading" | null>(null);
  const [binding, setBinding] = useState(false);
  const [message, setMessage] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function search(query: string) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setResults("loading");
    setMessage("");
    try {
      const contacts = await discoverDelegatedContacts(host, query, controller.signal);
      if (!controller.signal.aborted) setResults(contacts);
    } catch {
      if (!controller.signal.aborted) { setResults(null); setMessage(t(query ? "contactSearchFailed" : "recentContactsFailed")); }
    }
  }

  async function choose(contact: DelegatedContact) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    onSelect();
    setBinding(true);
    setMessage("");
    try {
      const verified = await bindDelegatedContact(host, contact, controller.signal);
      if (!controller.signal.aborted) { onSelect(verified); setResults(null); }
    } catch (error) {
      if (!controller.signal.aborted) {
        const status = (error as { ginnoStatus?: number })?.ginnoStatus;
        setMessage(t(status === 409 ? "contactSelectionExpired" : "contactBindFailed"));
      }
    } finally {
      if (!controller.signal.aborted) setBinding(false);
    }
  }

  return <div className="grid gap-2">
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" className={button} disabled={binding || disabled}
        onClick={() => void search("")}>{t("recentContacts")}</button>
      <input type="search" className={`${field} min-w-32 flex-[1_1_9rem]`} aria-label={t("contactQuery")}
        placeholder={t("contactQuery")} maxLength={80} value={text} disabled={binding || disabled}
        onChange={(event) => { request.current?.abort(); setText(event.target.value); setResults(null); setMessage(""); }}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
          event.preventDefault();
          if (text.trim()) void search(text.trim());
        }} />
      <button type="button" className={button} disabled={binding || disabled || !text.trim()}
        onClick={() => void search(text.trim())}>{t("searchContacts")}</button>
    </div>
    {binding && <p role="status" className="text-xs text-muted">{t("verifyingContact")}</p>}
    {results === "loading" && <p role="status" className="text-xs text-muted">{t("bindingsLoading")}</p>}
    {Array.isArray(results) && (results.length ?
      <ul aria-label={t("contactResults")} className="grid max-h-56 gap-1 overflow-auto rounded-md border border-line p-1">
        {results.map((contact) => <li key={JSON.stringify([contact.instance_id, contact.contact_ref])}>
          <button type="button" className={`${button} block w-full text-left`} disabled={binding || disabled}
            onClick={() => void choose(contact)}>
            <span className={`${plain} block font-medium text-txt`}>{contact.peer_label}</span>
            <span className={`${plain} block text-muted`}>{[contact.account_label, contact.detail].filter(Boolean).join(" · ")}</span>
          </button>
        </li>)}
      </ul> : <p role="status" className="text-xs text-muted">{t("noContactResults")}</p>)}
    {message && <p role="alert" className="text-xs text-red">{message}</p>}
  </div>;
}

function CreateForm({ client, pending, onCreated }: {
  client: DelegatedSessionState; pending: boolean; onCreated: (id: string) => void;
}) {
  const t = useTranslations("delegatedChat");
  const [directory, setDirectory] = useState<Awaited<ReturnType<typeof getDelegatedBindings>> | "loading" | "error">("loading");
  const [attempt, setAttempt] = useState(0);
  const [selected, setSelected] = useState("");
  const [goal, setGoal] = useState("");
  const [scope, setScope] = useState("");
  const [deadline, setDeadline] = useState("");
  const [resources, setResources] = useState<string[]>([]);
  const [path, setPath] = useState("");
  const [mode, setMode] = useState<DelegatedMode>("review");
  const [profile, setProfile] = useState(emptyProfile);
  const [error, setError] = useState("");
  const alive = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    void getDelegatedBindings(controller.signal).then((value) => {
      if (!controller.signal.aborted) setDirectory(value);
    }).catch(() => { if (!controller.signal.aborted) setDirectory("error"); });
    return () => controller.abort();
  }, [attempt]);
  const key = (binding: DelegatedBinding) => JSON.stringify([binding.instance_id, binding.binding_ref]);
  const bindings = typeof directory === "string" ? [] : directory.bindings;
  const binding = bindings.find((entry) => key(entry) === selected);
  const requiresConfirmation = binding?.capabilities?.requires_confirmation === true;
  const sendingMode = requiresConfirmation ? "review" : mode;
  const chooseBinding = (entry?: DelegatedBinding) => {
    setSelected(entry ? key(entry) : "");
    if (entry) setDirectory((current) => typeof current === "string" ? current : {
      ...current, bindings: [...current.bindings.filter((previous) => key(previous) !== key(entry)), entry],
    });
  };
  const addResources = (paths: string[]) => setResources((old) => Array.from(new Set([...old, ...paths])));

  async function create(event: FormEvent) {
    event.preventDefault();
    if (!binding || !goal.trim() || !scope.trim()) return;
    const date = deadline ? new Date(deadline) : null;
    if (date && !(date.getTime() > Date.now())) { setError(t("invalidDeadline")); return; }
    setError("");
    const created = await client.create({
      instance_id: binding.instance_id, binding_ref: binding.binding_ref, goal: goal.trim(), scope: scope.trim(),
      mode: sendingMode, resources, ...(date ? { expires_at: date.toISOString() } : {}),
      ...(Object.values(profile).some((part) => part.trim()) ? { profile } : {}),
    });
    if (alive.current && created) onCreated(created.id);
  }

  if (directory === "loading") return <p role="status" className="text-sm text-muted">{t("bindingsLoading")}</p>;
  if (directory === "error" || (!bindings.length && !directory.canDiscover)) return <BindingHelp failed={directory === "error"} retry={() => {
    setDirectory("loading");
    setAttempt((count) => count + 1);
  }} />;

  return <form className="grid gap-3" onSubmit={(event) => void create(event)}>
    <Field label={t("binding")}><select className={field} value={selected} onChange={(event) => setSelected(event.target.value)} required>
      <option value="">{t("chooseBinding")}</option>
      {bindings.map((entry) => <option key={key(entry)} value={key(entry)}>
        {t("bindingOption", { peer: entry.peer_label, account: entry.account_label, instance: entry.instance_id })}
        {bindings.some((other) => other !== entry && other.instance_id === entry.instance_id &&
          other.peer_label === entry.peer_label && other.account_label === entry.account_label) ? ` · ${entry.binding_ref}` : ""}
      </option>)}
    </select></Field>
    {directory.canDiscover && <ContactDiscovery host={client.host} onSelect={chooseBinding} disabled={pending} />}
    <Field label={t("goal")}><textarea className={field} rows={2} required value={goal} onChange={(event) => setGoal(event.target.value)} /></Field>
    <Field label={t("scope")}><textarea className={field} rows={2} required value={scope} onChange={(event) => setScope(event.target.value)} /></Field>
    <fieldset className={`${card} grid gap-2`}>
      <legend className="px-1 text-xs text-muted">{t("resources")}</legend>
      <p className="text-xs text-muted">{t("resourcesHint")}</p>
      {resources.map((item) => <div key={item} className={`${actions} justify-between`}>
        <span className={`${plain} text-xs text-txt`}>{item}</span>
        <button type="button" className={button} aria-label={t("removePath", { path: item })}
          onClick={() => setResources((old) => old.filter((value) => value !== item))}>{t("remove")}</button>
      </div>)}
      <Field label={t("filePath")}><input className={field} value={path} onChange={(event) => setPath(event.target.value)} /></Field>
      <div className={actions}>
        <button type="button" className={button} disabled={!path.trim()} onClick={() => {
          addResources([path.trim()]); setPath("");
        }}>{t("addPath")}</button>
        {isDesktop() && <button type="button" className={button} onClick={async () => {
          try {
            const { open } = await import("@tauri-apps/plugin-dialog");
            const files = await open({ multiple: true, directory: false });
            if (files) addResources(Array.isArray(files) ? files : [files]);
          } catch { setError(t("filePickerFailed")); }
        }}>{t("pickFiles")}</button>}
      </div>
    </fieldset>
    <Field label={t("deadline")}><input className={field} type="datetime-local" value={deadline} onChange={(event) => setDeadline(event.target.value)} /></Field>
    <SendingModeField mode={mode} requiresConfirmation={requiresConfirmation} disabled={pending} onChange={setMode} />
    <details className={card}>
      <summary className="cursor-pointer text-sm text-txt">{t("voice")}</summary>
      <div className="mt-3 grid gap-2"><ProfileFields profile={profile} onChange={setProfile} /></div>
    </details>
    {error && <p role="alert" className="text-sm text-red">{error}</p>}
    <div><button className={primary} disabled={pending || !binding || !goal.trim() || !scope.trim() || !!path.trim()}>
      {t("generateFirst")}</button></div>
  </form>;
}

function VoiceEditor({ client, snapshot, submit, pending }: {
  client: DelegatedSessionState; snapshot: DelegatedSnapshot; submit: Submit; pending: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const [profile, setProfile] = useState(snapshot.profile ?? emptyProfile);
  const [trial, setTrial] = useState("");
  const [result, setResult] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);


  async function tryVoice(kind: "preview" | "distill") {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setResult("");
    setError("");
    try {
      const text = await trialDelegatedChat(client.host, snapshot, kind === "preview"
        ? { action: kind, trial, profile } : { action: kind, samples: profile.samples }, crypto.randomUUID());
      if (client.get().mandates.find(({ id }) => id === snapshot.id)?.revision !== snapshot.revision) {
        setError(t("trialStale"));
        return;
      }
      if (kind === "preview") setResult(text);
      else setProfile((previous) => ({ ...previous, traits: text }));
    } catch { setError(t("trialFailed")); }
    finally { inFlight.current = false; setBusy(false); }
  }

  return <details className={card}>
    <summary className="cursor-pointer text-sm text-txt">{t("voice")}</summary>
    <div className="mt-3 grid gap-2">
      <fieldset className="grid gap-2 disabled:opacity-70" disabled={busy || pending}>
        <ProfileFields profile={profile} onChange={(value) => { setResult(""); setProfile(value); }} />
        <div><button type="button" className={button} disabled={!profile.samples.trim()}
          onClick={() => void tryVoice("distill")}>{t("distill")}</button></div>
        <Field label={t("trialInput")}><textarea className={field} rows={2} value={trial}
          onChange={(event) => { setResult(""); setTrial(event.target.value); }} /></Field>
        <div><button type="button" className={button} disabled={!trial.trim()}
          onClick={() => void tryVoice("preview")}>{t("preview")}</button></div>
        <div className={actions}>
          <button type="button" className={primary} onClick={() => void submit({ action: "set_profile", profile })}>{t("saveOnce")}</button>
          <button type="button" className={button} onClick={() => void submit({ action: "set_profile", profile, save_as: "contact" })}>{t("saveContact")}</button>
          <button type="button" className={button} onClick={() => void submit({ action: "set_profile", profile, save_as: "default" })}>{t("saveDefault")}</button>
        </div>
      </fieldset>
      {busy && <p role="status" className="text-xs text-muted">{t("callingModel")}</p>}
      {result && <div className="rounded bg-card2 p-2 text-sm">
        <span className="text-xs text-muted">{t("trialResult")}</span><p className={plain}>{result}</p>
      </div>}
      {error && <p role="alert" className="text-xs text-red">{error}</p>}
    </div>
  </details>;
}

function DraftCard({ snapshot, submit, pending }: { snapshot: DelegatedSnapshot; submit: Submit; pending: boolean }) {
  const t = useTranslations("delegatedChat");
  const draft = snapshot.draft!;
  const [text, setText] = useState(draft.text);
  const [editing, setEditing] = useState(false);
  const command = exactDraftAction(snapshot.phase === "ready" ? "start" : "approve", snapshot);
  const editable = Boolean(command);
  return <div className="grid gap-2">
    <h3 className="text-sm font-medium text-txt">{t(draft.approved ? "approvedDraft" : snapshot.phase === "ready" ? "firstDraft" : "draft")}</h3>
    <p className="text-xs text-muted">{t("to", { peer: snapshot.peer_label, account: snapshot.account_label })}</p>
    <p className={`${plain} text-sm text-txt`}>{draft.text}</p>
    {draft.reason && !["reply", "finish"].includes(draft.reason) && <p className={`${plain} text-xs text-muted`}>{draft.reason}</p>}
    {editing && <Field label={t("editDraft")}><textarea className={field} rows={4} value={text}
      onChange={(event) => setText(event.target.value)} /></Field>}
    {editable && <div className={actions}>
      {editing ? <>
        <button type="button" className={primary} disabled={pending || !text.trim() || text === draft.text}
          onClick={() => void submit({ action: "edit", draft_id: draft.id, text })}>{t("saveDraft")}</button>
        <button type="button" className={button} onClick={() => { setEditing(false); setText(draft.text); }}>{t("cancelEdit")}</button>
      </> : <>
        {command && <button type="button" className={primary} disabled={pending} onClick={() => void submit(command)}>
          {t(command.action === "start" ? "start" : "approve")}
        </button>}
        <button type="button" className={button} disabled={pending} onClick={() => setEditing(true)}>{t("editDraft")}</button>
        <button type="button" className={button} disabled={pending}
          onClick={() => void submit({ action: "regenerate", draft_id: draft.id })}>{t("regenerate")}</button>
      </>}
    </div>}
  </div>;
}

function MandateView({ snapshot, client, pending, invalidated }: {
  snapshot: DelegatedSnapshot; client: DelegatedSessionState; pending: boolean; invalidated: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const [guidance, setGuidance] = useState("");
  const [confirmEnd, setConfirmEnd] = useState(false);
  const { phase, pending_delivery: delivery } = snapshot;
  const ended = phase === "expired" || phase === "finished";
  const canGuide = !ended && phase !== "unknown";
  const draft = snapshot.draft;
  const submit: Submit = (command) => client.act(snapshot, command);
  const sourceQuestion = snapshot.question && [...snapshot.events].reverse().find((event) => event.kind === "decision");
  const questionQuotes = sourceQuestion ? snapshot.events.filter((event) => event.kind === "incoming" &&
    event.external_id && sourceQuestion.ref_ids?.includes(event.external_id)) : [];
  const date = snapshot.expires_at ? new Date(snapshot.expires_at) : null;

  async function guide(event: FormEvent) {
    event.preventDefault();
    if (guidance.trim() && await submit({ action: "guide", text: guidance })) setGuidance("");
  }

  return <div className="grid gap-3">
    <section className={`${card} grid gap-2`}>
      <div className={actions}><Status snapshot={snapshot} />
        <span className="text-xs text-muted">{snapshot.account_label} · {snapshot.instance_id}</span></div>
      <p className={`${plain} text-sm font-medium text-txt`}>{snapshot.goal}</p>
      <p className={`${plain} text-xs text-muted`}>{snapshot.scope}</p>
      {!!snapshot.resources?.length && <div className="text-xs text-muted">
        <p>{t("resources")}</p><ul className="mt-1 grid gap-0.5">{snapshot.resources.map((resource) => <li key={resource} className={plain}>{resource}</li>)}</ul>
      </div>}
      {date && !Number.isNaN(date.getTime()) && <p className="text-xs text-muted">{t("deadline")} · {date.toLocaleString()}</p>}
      {snapshot.summary && <p className={`${plain} rounded bg-card2 p-2 text-sm text-txt`}>{snapshot.summary}</p>}
      {snapshot.question && <div className="rounded bg-card2 p-2 text-sm">
        <p className="text-xs text-violet">{t("question")}</p>
        <p className={`${plain} mt-1 text-txt`}>{snapshot.question}</p>
        {questionQuotes.map((event) => <blockquote key={event.seq} className={`${plain} mt-1 border-l border-line2 pl-2 text-xs text-muted`}>
          {event.text}
        </blockquote>)}
        {!!sourceQuestion && !!sourceQuestion.ref_ids?.length && <p className={`${plain} mt-1 text-xs text-muted`}>
          {t("refs", { refs: sourceQuestion.ref_ids.join(" · ") })}
        </p>}
      </div>}
    </section>
    {invalidated && !ended && <p role="status" className="text-xs text-muted">{t("previousDraftInvalidated")}</p>}
    <DelegatedTimeline snapshot={snapshot} candidate={delivery ? <section className="grid gap-2" aria-label={t("verifyDelivery")}>
      <h3 className="text-sm font-medium text-txt">{t("verifyDelivery")}</h3>
      <p className="text-xs text-muted">{t("verifyDeliveryHelp")}</p>
      <p className={`${plain} text-sm text-txt`}>{delivery.text}</p>
      <div className={actions}>
        <button type="button" className={button} disabled={pending}
          onClick={() => void submit({ action: "verify_delivery", send_key: delivery.send_key, verification: "sent" })}>{t("verifiedSent")}</button>
        <button type="button" className={button} disabled={pending}
          onClick={() => void submit({ action: "verify_delivery", send_key: delivery.send_key, verification: "not_sent" })}>{t("verifiedNotSent")}</button>
      </div>
    </section> : draft && !ended ?
      <DraftCard key={JSON.stringify([draft.id, snapshot.revision, draft.text])} snapshot={snapshot} submit={submit} pending={pending} /> : undefined} />
    {!draft && phase === "error" && <div><button type="button" className={button} disabled={pending}
      onClick={() => void submit({ action: "regenerate" })}>{t("regenerate")}</button></div>}
    {canGuide && <form className={`${card} grid gap-2`} onSubmit={(event) => void guide(event)}>
      <Field label={t("privateGuide")}><textarea className={field} rows={2} value={guidance}
        onChange={(event) => setGuidance(event.target.value)} /></Field>
      <div><button className={primary} disabled={pending || !guidance.trim()}>{t(snapshot.question ? "answerPrivately" : "sendGuide")}</button></div>
    </form>}
    {!ended && <>
      <VoiceEditor key={JSON.stringify(snapshot.profile)} client={client} snapshot={snapshot} submit={submit} pending={pending} />
      <div className={`${card} grid gap-2`}>
        <SendingModeField mode={snapshot.mode} requiresConfirmation={snapshot.requires_confirmation === true}
          disabled={pending || phase === "unknown"}
          onChange={(mode) => void submit({ action: "set_mode", mode })} />
        <div className={actions}>
          {(phase === "taken" || phase === "error" || phase === "unknown") && <button type="button" className={primary} disabled={pending}
            onClick={() => void submit({ action: "resume" })}>{t(phase === "unknown" ? "checkAndResume" : "resume")}</button>}
          {phase !== "taken" && phase !== "unknown" && <button type="button" className={button} disabled={pending}
              onClick={() => void submit({ action: "take_over" })}>{t("takeOver")}</button>}
          {confirmEnd ? <>
            <button type="button" className={`${button} text-red`} disabled={pending} onClick={() => void submit({ action: "end" })}>
              {t("confirmEnd")}
            </button>
            <button type="button" className={button} onClick={() => setConfirmEnd(false)}>{t("cancelEdit")}</button>
          </> : <button type="button" className={button} disabled={pending} onClick={() => setConfirmEnd(true)}>{t("end")}</button>}
        </div>
      </div>
    </>}
  </div>;
}

export function DelegatedPanel({ surface }: { surface: Surface }) {
  const t = useTranslations("delegatedChat");
  const heading = useRef<HTMLHeadingElement>(null);
  const { client, target, state } = surface;
  const open = Boolean(target);
  useEffect(() => { if (open) heading.current?.focus({ preventScroll: true }); }, [open, client]);
  if (!client || !target) return null;
  const selected = target === "create" ? null : state.mandates.find((snapshot) => snapshot.id === target.id);
  return <aside className={`${styles.panel} z-40 flex min-h-0 shrink-0 flex-col border-l border-line bg-bg`} aria-labelledby="delegated-chat-title">
    <div className="flex items-center gap-2 border-b border-line px-3 py-2">
      <button type="button" className={`${button} inline-flex items-center gap-1`} onClick={surface.close}>
        <ArrowLeft aria-hidden className="h-3.5 w-3.5" />{t("back")}
      </button>
      <h2 id="delegated-chat-title" ref={heading} tabIndex={-1} className="min-w-0 break-words text-sm font-semibold text-txt">
        {target === "create" ? t("launch") : selected ? t("windowTitle", { peer: selected.peer_label }) : t("mandates")}
      </h2>
    </div>
    <div className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain p-3">
      {state.error && <div role="alert" className={`${card} grid gap-2 text-xs text-red`}>
        <p>{t(state.error.conflict ? "conflict" : "requestFailed")}</p>
        {!state.error.conflict && <p className={plain}>{state.error.detail}</p>}
        <div><button type="button" className={button} onClick={async () => {
          if (await client.refresh(undefined, selected?.id, true)) client.clearError();
        }}>{t("refresh")}</button></div>
      </div>}
      {target === "create" && <CreateForm key={JSON.stringify(client.host)} client={client} pending={state.pending} onCreated={(id) => surface.open({ id })} />}
      {selected && <MandateView key={JSON.stringify([client.host, selected.id])} snapshot={selected} client={client} pending={state.pending} invalidated={state.invalidated.has(selected.id)} />}
    </div>
  </aside>;
}
