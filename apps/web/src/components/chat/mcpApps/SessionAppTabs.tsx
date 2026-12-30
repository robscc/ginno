"use client";

import { useEffect, useRef, useState } from "react";
import { CloseButton } from "@/components/CloseButton";
import { FolderOpen, ChevronRight, History, Link2, MessageSquare, Pin, PinOff, Plus, Puzzle, Search, X } from "lucide-react";
import { shortCopy } from "./diagramReference";
import { useLocale, useTranslations } from "next-intl";
import { readAppEntry, toolsWithUi } from "@/lib/api/mcpApps";
import type { McpToolUiInfo } from "@/lib/mcpApps";
import { useMcpAppPreview } from "./McpAppPreviewContext";
import { uploadFile } from "@/lib/api/workspace";
import { appKey, isLocalDiagram, localDiagram, tabLabel } from "./workspace";
import { pageReference, referenceLabels, targetPage } from "./pageReference";
import { useMcpToolsWithUi } from "./useMcpToolsWithUi";

const control = "[@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch inline-flex h-7 shrink-0 items-center justify-center gap-1 rounded-md px-2 text-xs text-muted hover:bg-card2 hover:text-txt aria-pressed:bg-violet/10 aria-pressed:text-violet";
const item = "flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-left text-sm hover:bg-card2 focus-visible:outline-offset-[-2px] disabled:opacity-60";
const tile = "grid size-8 shrink-0 place-items-center rounded-lg";
const section = "mb-1 mt-2 px-1 text-meta font-medium text-muted first:mt-0";

/** Empty workspaces use only the header launcher. Keep the picker outside
 * the tab list so its dialog can finish opening the first tab. */
export function SessionAppLauncher({ compact }: { compact: boolean }) {
  const preview = useMcpAppPreview();
  const t = useTranslations("chat.mcpApp");
  const [picker, setPicker] = useState(false);
  if (!preview?.sessionId || preview.workspace.tabs.length) return null;
  return <>
    <button type="button" aria-label={t("add")} aria-haspopup="dialog" title={t("add")}
      className="ui-action-icon flex h-8 items-center justify-center gap-1 rounded-lg px-1.5 text-xs text-muted hover:bg-card hover:text-txt"
      onClick={() => setPicker(true)}>
      <Puzzle size={16} />{!compact && <span>{t("add")}</span>}
    </button>
    {picker && <AppPicker dismiss={() => setPicker(false)} />}
  </>;
}

export function SessionAppTabs() {
  const preview = useMcpAppPreview();
  return preview?.workspace.tabs.length ? <OpenTabs /> : null;
}

function OpenTabs() {
  const preview = useMcpAppPreview();
  const t = useTranslations("chat.mcpApp");
  const catalog = useMcpToolsWithUi();
  const [picker, setPicker] = useState(false);
  const strip = useRef<HTMLDivElement>(null);
  const drag = useRef<string>();
  const selected = preview?.workspace.selected;
  useEffect(() => {
    strip.current?.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [selected]);
  if (!preview?.sessionId) return null;
  const { workspace: ws, activate, arrange, close } = preview;
  const labels = ws.tabs.map(({ target }) => referenceLabels(targetPage(target),
    target.app.entry ? { ...catalog, [target.app.tool]: target.app } : catalog));
  return (
    <nav aria-label={t("tabs")} className="flex min-w-0 shrink-0 items-center gap-1 border-b border-line bg-panel px-2 py-1">
      <button type="button" className={control} aria-pressed={!selected} onClick={() => activate(null)}>
        <MessageSquare size={14} />{t("conversation")}
      </button>
      <div ref={strip} className="flex min-w-0 gap-1 overflow-x-auto">
        {ws.tabs.map(({ target, pinned }, index) => {
          const key = appKey(target);
          const { label, hint } = labels[index];
          const collision = labels.some((other, i) => i !== index && other.label === label);
          const copy = isLocalDiagram(target) ? shortCopy(target.instanceId!, ws.tabs.map(tab => tab.target)) : "";
          const suffix = copy && `${copy} · ${t("pageNumber", { page: target.view!.id.slice(5) })}`;
          const title = copy ? `${label} ${suffix}` : collision ? `${label} · ${target.instanceId || target.app.server}` : label;
          const active = key === selected;
          return (
            <div key={key} draggable className={`flex shrink-0 items-center rounded-md ${active ? "bg-violet/10 text-violet" : "text-muted hover:bg-card2"}`}
              onDragStart={e => { drag.current = key; e.dataTransfer.setData("text/plain", title); }}
              onDragOver={e => { if (drag.current) e.preventDefault(); }} onDragEnd={() => { drag.current = undefined; }}
              onDrop={e => { e.preventDefault(); if (drag.current) arrange(drag.current, key); drag.current = undefined; }}>
              <button type="button" className="flex h-7 items-center gap-1.5 pl-2 text-xs [@media(pointer:coarse)]:min-h-ui-touch" title={hint} aria-pressed={active}
                onKeyDown={e => {
                  if (!e.altKey || !["ArrowLeft", "ArrowRight"].includes(e.key)) return;
                  e.preventDefault();
                  const other = ws.tabs[index + (e.key === "ArrowLeft" ? -1 : 1)];
                  if (other) arrange(key, appKey(other.target));
                }} onClick={() => activate(key)}>
                <Puzzle size={14} /><span className="max-w-[12rem] truncate">{copy ? label : title}</span>{suffix && <span>{suffix}</span>}
              </button>
              <button type="button" className={control} title={t(pinned ? "unpin" : "pin")}
                aria-label={`${t(pinned ? "unpin" : "pin")} ${title}`} onClick={() => arrange(key)}>
                {pinned ? <PinOff size={13} /> : <Pin size={13} />}
              </button>
              {!pinned && <CloseButton label={`${t("closeTab")} ${title}`} title={t("closeTab")} onClick={() => close(key)} />}
            </div>
          );
        })}
      </div>
      <button type="button" aria-label={t("add")} aria-haspopup="dialog" title={t("add")} className={control} onClick={() => setPicker(true)}><Plus size={16} /></button>
      {picker && <AppPicker dismiss={() => setPicker(false)} />}
    </nav>
  );
}

function AppPicker({ dismiss }: { dismiss: () => void }) {
  const preview = useMcpAppPreview()!;
  const t = useTranslations("chat.mcpApp");
  const ref = useRef<HTMLDialogElement>(null);
  const searchField = useRef<HTMLInputElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  function cancel() {
    // Close while still attached, so native dialog focus restoration can run.
    ref.current?.close();
    dismiss();
  }
  const [catalogError, setCatalogError] = useState(false);
  const filePicker = useRef<HTMLInputElement>(null);
  const [search, setSearch] = useState("");
  const [apps, setApps] = useState<Record<string, McpToolUiInfo>>();
  const [server, setServer] = useState("");
  const [pending, setPending] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState("");
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    const initial = window.matchMedia("(pointer: coarse)").matches ? heading : searchField;
    initial.current?.focus({ preventScroll: true });
    setCatalogError(false);
    setError("");
    setApps(undefined);
    setServer("");
    let live = true;
    toolsWithUi.refresh().then(map => {
      if (live) setApps(map);
    }, () => { if (live) { setCatalogError(true); setError(t("unavailable")); } });
    return () => { live = false; el.close(); };
  }, [t, attempt]);
  const matches = (s: string) => s.toLowerCase().includes(search.trim().toLowerCase());
  const entries = apps && Object.values(apps).filter(app => app.entry);
  const available = preview.recent.filter(({ target }) => {
    const current = apps?.[target.app.tool];
    return current?.server === target.app.server && current.resourceUri === target.app.resourceUri;
  });
  const servers = [...new Set([...(entries ?? []).map(app => app.server),
    ...available.map(tab => tab.target.app.server)])].sort();
  const recent = available.filter(tab => !server || tab.target.app.server === server)
    .map(tab => ({ tab, ...referenceLabels(targetPage(tab.target), apps ?? {}) }))
    .filter(({ tab, label, hint }) => matches(`${label} ${hint} ${tabLabel(tab.target)} ${tab.target.app.server}`));
  const filtered = entries?.filter(app => (!server || app.server === server) && matches(`${app.entry!.title} ${app.server} ${app.entry!.name}`));
  async function launch(app: McpToolUiInfo) {
    if (pending || !app.entry || !preview.sessionId) return;
    const sessionId = preview.sessionId;
    setPending(app.entry.title);
    setError("");
    try {
      const update = await readAppEntry(app);
      if (!update) throw new Error(t("unavailable"));
      if (!ref.current?.open) return;
      const prior = preview.recent.find(r => r.target.app.server === app.server && r.target.app.resourceUri === app.resourceUri
        && r.target.instanceId === update.instanceId);
      preview.open({ sessionId, app, instanceId: update.instanceId }, update.result, prior?.chatCallId, true);
      dismiss();
    } catch {
      setError(t("referenceFailed"));
      setPending(undefined);
    }
  }
  return (
    <dialog ref={ref} aria-label={t("add")} onCancel={e => { e.preventDefault(); cancel(); }} onClick={e => { if (e.target === ref.current) cancel(); }}
      className="m-auto w-[min(29rem,calc(100vw-1.5rem))] max-w-none rounded-xl border border-line bg-panel text-txt shadow-xl backdrop:bg-black/35">
      <div className="flex max-h-[min(80dvh,42rem)] flex-col gap-3 overflow-y-auto p-4 [&>*:not(:last-child)]:shrink-0">
        <div className="flex items-center justify-between gap-3">
          <h2 ref={heading} tabIndex={-1} className="text-base font-semibold text-txt">{t("add")}</h2>
          <CloseButton label={t("pickerClose")} onClick={cancel} />
        </div>
        <input ref={filePicker} hidden type="file" accept=".drawio,.dio" onChange={async e => {
          const file = e.target.files?.[0];
          e.target.value = "";
          const sid = preview.sessionId;
          if (!sid || !file || pending) return;
          setError("");
          setPending(file.name);
          try {
            if (!/\.(drawio|dio)$/i.test(file.name)) throw new Error();
            if (file.size > 100 * 1024 * 1024) throw new Error();
            const root = new DOMParser().parseFromString(await file.text(), "application/xml").documentElement;
            if (root.nodeName !== "mxGraphModel" && !(root.nodeName === "mxfile" && root.querySelector("diagram"))) throw new Error();
            const entry = (await uploadFile(sid, file)).file;
            if (!entry) throw new Error();
            if (!ref.current?.open) return;
            preview.open(localDiagram(sid, entry.id, entry.name), { content: [] });
            dismiss();
          } catch {
            setError(t("diagramFailed"));
            setPending(undefined);
          }
        }} />
        <div className="flex flex-wrap gap-2">
          <label className="flex min-h-ui-control min-w-0 flex-[1_1_14rem] items-center gap-2 rounded-lg border border-line bg-base px-3 text-muted focus-within:border-violet/70 focus-within:ring-2 focus-within:ring-violet/10 [@media(pointer:coarse)]:min-h-ui-touch">
            <Search size={16} aria-hidden className="shrink-0" />
            <input ref={searchField} type="search" aria-label={t("search")} autoComplete="off"
              className="min-w-0 flex-1 bg-transparent py-2 text-sm text-txt outline-none placeholder:text-muted"
              placeholder={t("search")} value={search} onChange={e => setSearch(e.target.value)} />
          </label>
          {servers.length > 1 && <select aria-label={t("filterServer")} value={server}
            onChange={e => setServer(e.target.value)} className="ui-control min-w-0 max-w-full flex-[1_1_8rem] truncate border border-line bg-base text-body">
            <option value="">{t("allServers")}</option>
            {servers.map(name => <option key={name} value={name}>{name}</option>)}
          </select>}
        </div>
        <button type="button" className={`${item} border border-line`} disabled={!!pending} onClick={() => filePicker.current?.click()}>
          <span className={`${tile} bg-orange/10 text-orange`}><FolderOpen size={18} aria-hidden /></span>
          <span className="min-w-0 flex-1"><span className="block font-medium">{t("localDiagram")}</span>
            <span className="mt-0.5 block text-meta text-muted">{t("localHint")}</span></span>
          <ChevronRight size={16} className="shrink-0 text-muted" aria-hidden />
        </button>
        <div className="min-h-[4.5rem] overflow-y-auto overscroll-contain">
          {recent.length > 0 && <h3 className={section}>{t("recent")}</h3>}
          {recent.map(({ tab, label, hint }) => <button type="button" title={hint} key={appKey(tab.target)} className={item} disabled={!!pending}
            onClick={() => { preview.open(tab.target, tab.result!, tab.chatCallId); dismiss(); }}>
            <span className={`${tile} bg-card2 text-muted`}><History size={17} aria-hidden /></span>
            <span className="min-w-0 flex-1"><span className="block truncate font-medium">{label}</span>
              <span className="block truncate text-meta text-muted">{tab.target.instanceId ?? tab.target.app.server}</span></span>
            <ChevronRight size={16} className="shrink-0 text-muted" aria-hidden /></button>)}
          {!!filtered?.length && <h3 className={section}>{t("entry")}</h3>}
          {filtered?.map(app => <button type="button" key={app.tool} className={item} disabled={!!pending}
            title={`${app.entry!.title} · ${app.server} · ${app.entry!.name}()`} onClick={() => void launch(app)}>
            <span className={`${tile} bg-violet/10 text-violet`}><Puzzle size={17} aria-hidden /></span>
            <span className="min-w-0 flex-1"><span className="block truncate font-medium">{app.entry!.title}</span>
              {servers.length > 1 && <span className="block truncate text-meta text-muted">{app.server}</span>}</span>
            <span className="text-meta text-muted">{t("readOnly")}</span>
            <ChevronRight size={16} className="shrink-0 text-muted" aria-hidden /></button>)}
          {error ? <div role="alert" className="flex flex-wrap items-center gap-2 p-2 text-body text-red">{error}
            {catalogError && <button className="ui-action text-violet hover:bg-card2" type="button" onClick={() => setAttempt(n => n + 1)}>{t("retryCatalog")}</button>}</div>
            : (pending || !entries) ? <p role="status" className="break-words px-2 py-1 text-body text-muted">{pending ? t("entryLoading", { label: pending }) : t("loading")}</p>
            : !recent.length && !filtered?.length && <div role="status" className="px-2 py-1 text-body text-muted">
              {search || server ? <>{t("noMatch")} <button type="button" className="ui-action text-violet hover:bg-card2"
                onClick={() => { setSearch(""); setServer(""); searchField.current?.focus(); }}>{t("resetFilter")}</button></> : t("emptyPicker")}
            </div>}
        </div>
      </div>
    </dialog>
  );
}

export function AppReference() {
  const preview = useMcpAppPreview();
  const t = useTranslations("chat.mcpApp");
  const catalog = useMcpToolsWithUi();
  const locale = useLocale();
  if (!preview?.active || !pageReference(preview.active.target)) return null;
  const attached = !preview.workspace.detached;
  const { label, source, hint } = referenceLabels(targetPage(preview.active.target), catalog);
  const { target } = preview.active;
  const local = isLocalDiagram(target);
  const { file, invalid, check } = preview.copy;
  const number = local && shortCopy(target.instanceId!, preview.workspace.tabs.map(tab => tab.target));
  const modified = local && file && new Date(file.mtime * 1000).toLocaleString(locale);
  return <div className="min-w-0 flex-1">
    <button type="button" onClick={preview.toggleReference} aria-pressed={attached}
      title={`${t(local ? "localDiagramHint" : "referenceHint")} · ${hint}`} className={`${control} ui-action min-w-0 max-w-full shrink !h-auto min-h-7 flex-wrap`}>
      <Link2 size={13} aria-hidden /><span>{t(attached ? "attached" : "attach")}</span>
      <span className="max-w-full truncate">· {!local && source && `${source} › `}<bdi>{local && file ? file.name : label}</bdi></span>
      {local && <span className="shrink-0">{number} · {t("pageNumber", { page: target.view!.id.slice(5) })}</span>}
      {attached && <X size={13} />}
    </button>
    {attached && <div className="px-2 text-meta text-muted">
      {local && invalid ? <span role="alert" className="text-body text-red">{t("copyUnavailable")}
        <button type="button" className={control} onClick={() => void check()}>{t("retryCopy")}</button></span>
        : <>{modified && <time>{t("modified", { time: modified })} · </time>}{t("unsynced")}</>}
    </div>}
  </div>;
}
