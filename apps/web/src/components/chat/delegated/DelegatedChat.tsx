"use client";

import { RecipientStatus } from "./RecipientStatus";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft, ArrowUpRight, ChevronRight, MessagesSquare, Plus, X } from "lucide-react";
import { delegatedSource, type DelegatedAddress } from "@/lib/delegatedReferences";
import { TopBarFuncButton } from "@/components/shell/TopBarFuncButton";
import { detachDelegation, returnToOwner } from "./delegatedWindows";
import { trialDelegatedChat, type DelegatedAction, type DelegatedBindingConflict, type DelegatedMode,
  type DelegatedProfile, type DelegatedSnapshot } from "@/lib/api/delegatedChat";
import { CreateForm, SendingModeField } from "./CreateForm";
import { delegationPeer, delegatedAttention, delegatedEnded, delegatedFinalReport, exactDraftAction, type DelegatedSessionState } from "./sessionState";
import { Status } from "./Status";
import { MandateView } from "./MandateView";
import type { useDelegatedChat } from "./useDelegatedChat";
import styles from "./delegated.module.css";

const button = "max-sm:min-h-11 rounded-md border border-line2 px-2.5 py-1.5 text-xs text-txt hover:bg-hover disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet";
const primary = `${button} border-violet text-violet`;
const field = "min-w-0 w-full rounded-md border border-line2 bg-bg px-2.5 py-1.5 text-sm text-txt focus:outline-none focus:border-violet";
const card = "rounded-lg border border-line bg-card p-3";
const actions = "flex flex-wrap items-center gap-2";
const plain = "select-text whitespace-pre-wrap break-words [overflow-wrap:anywhere]";
const emptyProfile: DelegatedProfile = { name: "", traits: "", samples: "" };
const voicePresets = { snippets: 3, direct: 1, warm: 2, formal: 1 } as const;
const voicePresetIds = Object.keys(voicePresets) as (keyof typeof voicePresets)[];
const messageCounts = [1, 2, 3, 4, 5];

type Surface = ReturnType<typeof useDelegatedChat>;
type Submit = (command: DelegatedAction) => Promise<DelegatedSnapshot | undefined> | undefined;

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="grid gap-1 text-xs text-muted"><span>{label}</span>{children}</label>;
}


export function DelegatedLauncher({ surface }: { surface: Surface }) {
  const t = useTranslations("delegatedChat");
  if (!surface.client) return null;
  const count = surface.state.mandates.filter(delegatedAttention).length;
  const active = surface.state.mandates.some((snapshot) => !delegatedEnded(snapshot));
  const title = count ? `${t("mandates")} · ${t("attentionCount", { count })}` : t("mandates");
  return <TopBarFuncButton title={title} open={!!surface.target} controls="delegated-chat-panel" count={count}
    dot={active ? "var(--st-ok)" : undefined} badgeColor="var(--st-missed)"
    onClick={(event) => surface.target ? surface.close() : surface.open("list", event.currentTarget)}>
    <MessagesSquare aria-hidden className="h-4 w-4" />
  </TopBarFuncButton>;
}

function DelegatedList({ surface }: { surface: Surface }) {
  const t = useTranslations("delegatedChat");
  const mandates = [...surface.state.mandates].reverse();
  const attention = mandates.filter(delegatedAttention);
  const active = mandates.filter((item) => !delegatedEnded(item) && !delegatedAttention(item));
  const history = mandates.filter((item) => delegatedEnded(item) && !delegatedAttention(item));
  const rows = (items: DelegatedSnapshot[]) => <ul className="grid gap-1">
    {items.map((item) => <li key={item.id}>
      <button type="button" onClick={() => surface.open({ id:item.id })}
        className="grid w-full grid-cols-[minmax(0,1fr)_auto_auto] items-center gap-2 rounded-lg p-2 text-left hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
        <span className="grid min-w-0 gap-0.5">
          <span className="truncate text-sm font-medium text-txt">{delegationPeer(item)}</span>
          <span className="truncate text-xs text-muted">{item.goal}</span>
          <RecipientStatus contacts={item.contacts} />
        </span>
        <Status snapshot={item} />
        <ChevronRight aria-hidden className="size-3.5 text-faint" />
      </button>
    </li>)}
  </ul>;
  return <div className="grid gap-4">
    {attention.length > 0 && <section className="grid gap-1" aria-label={t("attentionGroup")}>
      <h3 className="px-2 text-xs font-medium text-muted">{t("attentionGroup")}</h3>
      {rows(attention)}
    </section>}
    {active.length > 0 && <section className="grid gap-1" aria-label={t("activeGroup")}>
      <h3 className="px-2 text-xs font-medium text-muted">{t("activeGroup")}</h3>
      {rows(active)}
    </section>}
    {history.length > 0 && <details className="border-t border-line px-2 pt-3">
      <summary className="cursor-pointer text-xs font-medium text-muted">{t("historyGroup", { count: history.length })}</summary>
      <div className="mt-1">{rows(history)}</div>
    </details>}
    {!mandates.length && !surface.state.error && <p className="px-2 py-4 text-sm text-muted">{t(surface.state.loaded ? "noMandates" : "loadingMandates")}</p>}
  </div>;
}

function VoicePreset({ profile, onChange }: { profile: DelegatedProfile; onChange: (value: DelegatedProfile) => void }) {
  const t = useTranslations("delegatedChat");
  const preset = voicePresetIds.find((id) => t(`voicePresets.${id}.name`) === profile.name);
  return <div className="grid gap-1">
    <Field label={t("voicePreset")}><select className={field} value={preset ?? ""} onChange={(event) => {
      const id = voicePresetIds.find((key) => key === event.target.value);
      onChange(id ? { name: t(`voicePresets.${id}.name`), traits: t(`voicePresets.${id}.traits`),
        samples: t(`voicePresets.${id}.sample`), message_count: voicePresets[id] } : emptyProfile);
    }}>
      <option value="">{t("customVoice")}</option>
      {voicePresetIds.map((id) => <option key={id} value={id}>{t(`voicePresets.${id}.name`)}</option>)}
    </select></Field>
    {preset && <p className={`${plain} text-xs text-muted`}>{t(`voicePresets.${preset}.sample`)}</p>}
  </div>;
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
    <Field label={t("messageCount")}><select className={field} value={profile.message_count ?? 1}
      onChange={(event) => onChange({ ...profile, message_count: Number(event.target.value) })}>
      {messageCounts.map((count) => <option key={count} value={count}>{t("upToMessages", { count })}</option>)}
    </select></Field>
  </>;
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
        <VoicePreset profile={profile} onChange={(value) => { setResult(""); setProfile(value); }} />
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
export function DelegatedPanel({ surface, ownerTitle, onQuote, detached = false }: {
  surface: Surface;
  ownerTitle: string;
  onQuote: (address: DelegatedAddress) => void;
  detached?: boolean;
}) {
  const t = useTranslations("delegatedChat");
  const heading = useRef<HTMLHeadingElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const aside = useRef<HTMLElement>(null);
  const { client, target, state } = surface;
  const [windowFailed, setWindowFailed] = useState(false);
  const id = typeof target === "object" ? target?.id : undefined;
  const source = typeof target === "object" ? target?.source : undefined;
  const selected = id ? state.mandates.find((item) => item.id === id) : undefined;
  const selectedId = selected?.id;
  const address = client && selectedId ? { ...client.host, mandate_id: selectedId } : undefined;
  useEffect(() => {
    setWindowFailed(false);
    if (!target) return;
    if (body.current) body.current.scrollTop = 0;
    heading.current?.focus({ preventScroll: true });
    // The selected source scrolls separately, after its snapshot is loaded.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target, client]);
  useEffect(() => {
    if (source === undefined || !selectedId) return;
    const entry = aside.current?.querySelector<HTMLElement>(`[data-delegated-source="${source}"]`);
    entry?.focus({ preventScroll: true });
    entry?.scrollIntoView({ block: "center" });
  }, [target, source, selectedId]);
  if (!client || !target) return null;
  const submit: Submit = (command) => (selected ? client.act(selected, command) : undefined);
  return <aside ref={aside} id="delegated-chat-panel"
    className={`${detached ? "h-dvh w-full" : styles.panel} z-40 flex min-h-0 min-w-0 shrink-0 flex-col bg-panel`}
    aria-labelledby="delegated-chat-title" onKeyDown={(event) => {
      if (!detached && event.key === "Escape" && !event.defaultPrevented && !event.nativeEvent.isComposing) {
        event.preventDefault(); event.stopPropagation(); surface.close();
      }
    }}>
    <div className="grid gap-2 border-b border-line px-3 py-2.5">
      <div className="flex min-h-8 items-center gap-1.5">
        {!detached && target !== "list" && <button type="button" className={`${button} inline-flex items-center gap-1`}
          onClick={() => surface.open("list")}><ArrowLeft aria-hidden className="size-3.5" />{t("backToList")}</button>}
        <div className="ml-auto flex items-center gap-1.5">
          {target === "list" && <button type="button" className={`${primary} inline-flex items-center gap-1`}
            onClick={() => surface.open("create")}><Plus aria-hidden className="size-3.5" />{t("launch")}</button>}
          {address && (detached ? <button type="button" className={button}
            onClick={() => returnToOwner({ address, action: "open" })}>{t("backToOwner")}</button> :
            <button type="button" className={`${button} inline-flex items-center gap-1`} onClick={async () => {
              if (await detachDelegation(address)) surface.close(false);
              else setWindowFailed(true);
            }}><ArrowUpRight aria-hidden className="size-3.5" />{t("detach")}</button>)}
          {!detached && <button type="button" className={`${button} inline-flex items-center justify-center p-2`}
            aria-label={t("closePanel")} title={t("closePanel")} onClick={() => surface.close()}><X aria-hidden className="size-4" /></button>}
        </div>
      </div>
      <h2 id="delegated-chat-title" ref={heading} tabIndex={-1} className="min-w-0 break-words text-base font-semibold text-txt">
        {target === "create" ? t("launch") : selected ? t("windowTitle", { peer: delegationPeer(selected) }) : t("mandates")}
      </h2>
      {selected && <p className="truncate text-xs text-muted" data-delegated-channel>{selected.account_label} · {selected.instance_id}</p>}
      {(detached || ownerTitle) && <p className={`${plain} text-xs text-muted`}>{t("ownerLabel", { title: ownerTitle || client.host.session_id })}</p>}
      {windowFailed && <p role="alert" className="text-xs text-muted">{t("detachFailed")}</p>}
      {state.error && !(target === "create" && state.error.binding) &&
        <div role="alert" className={`${card} grid gap-2 text-xs text-red`}>
        <p>{t(state.error.conflict ? "conflict" : "requestFailed")}</p>
        {!state.error.conflict && <p className={plain}>{state.error.detail}</p>}
        <div><button type="button" className={button} onClick={async () => {
          if (await client.refresh(undefined, id, true)) client.clearError();
        }}>{t("refresh")}</button></div>
      </div>}
    </div>
    {selected && selectedId ? <MandateView key={selectedId} snapshot={selected} client={client} pending={state.pending}
      invalidated={state.invalidated.has(selectedId)} onQuote={onQuote}
      modeField={<div className="min-w-36 flex-1 basis-36"><SendingModeField mode={selected.mode}
        requiresConfirmation={selected.requires_confirmation === true} disabled={state.pending || selected.phase === "unknown"}
        onChange={(mode) => void submit({ action: "set_mode", mode })} /></div>}
      settings={<VoiceEditor key={JSON.stringify(selected.profile)} client={client} snapshot={selected} submit={submit} pending={state.pending} />}
      onReview={detached ? undefined : () => {
        surface.close(false);
        requestAnimationFrame(() => {
          const report = document.getElementById(`delegated-feedback-${selectedId}`);
          report?.focus({ preventScroll: true });
          report?.scrollIntoView({ block: "center" });
        });
      }} />
      : <div ref={body} className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain p-3">
      {target === "list" && <DelegatedList surface={surface} />}
      {target === "create" && <CreateForm key={JSON.stringify(client.host)} client={client} pending={state.pending}
        bindingConflict={state.error?.binding} onCreated={(newId) => surface.open({ id: newId })} />}
      {id && !selected && !state.error && <p role="status" className="text-sm text-muted">{t("loadingMandates")}</p>}
    </div>}
  </aside>;
}
