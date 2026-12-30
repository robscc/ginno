"use client";

import { useEffect, useRef, useState } from "react";
import { Link2, MessageSquare, Pin, PinOff, Plus, Puzzle, Search, X } from "lucide-react";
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
const item = "flex min-h-10 w-full items-center gap-2 rounded-md px-2 text-left text-sm hover:bg-card2";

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
              {!pinned && <button type="button" className={control} aria-label={`${t("closeTab")} ${title}`}
                title={t("closeTab")} onClick={() => close(key)}><X size={14} /></button>}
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
    el.querySelector("input")?.focus();
    setError("");
    setApps(undefined);
    setServer("");
    let live = true;
    toolsWithUi.refresh().then(map => {
      if (live) setApps(map);
    }, () => { if (live) setError(t("unavailable")); });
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
    <dialog ref={ref} aria-label={t("add")} onCancel={dismiss} onClick={e => { if (e.target === ref.current) dismiss(); }}
      className="m-auto max-h-[80vh] w-[min(26rem,90vw)] rounded-xl border border-line bg-panel text-txt shadow-xl backdrop:bg-black/40">
      <div className="space-y-2 p-4">
        <div className="flex items-center justify-between"><h2 className="text-sm font-semibold">{t("add")}</h2>
          <button type="button" className={control} aria-label={t("cancel")} onClick={dismiss}><X size={16} /></button></div>
        <input ref={filePicker} hidden type="file" accept=".drawio,.dio" onChange={async e => {
          const file = e.target.files?.[0];
          e.target.value = "";
          const sid = preview.sessionId;
          if (!sid || !file || pending) return;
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
        <button type="button" className={item} disabled={!!pending} onClick={() => filePicker.current?.click()}>
          <Plus size={15} />{t("localDiagram")}</button>
        <label className="flex items-center gap-2 rounded-md border border-line2 bg-base px-2"><Search size={14} />
          <input type="search" className="min-w-0 flex-1 bg-transparent py-2 text-sm outline-none" placeholder={t("search")} value={search}
            onChange={e => setSearch(e.target.value)} /></label>
        {servers.length > 1 && <select aria-label={t("filterServer")} value={server}
          onChange={e => setServer(e.target.value)} className="ui-control w-full border border-line2 bg-base text-sm">
          <option value="">{t("allServers")}</option>
          {servers.map(name => <option key={name} value={name}>{name}</option>)}
        </select>}
        {recent.length > 0 && <p className="text-xs text-muted">{t("recent")}</p>}
        {recent.map(({ tab, label, hint }) => <button type="button" title={hint} key={appKey(tab.target)} className={item} disabled={!!pending}
          onClick={() => { preview.open(tab.target, tab.result!, tab.chatCallId); dismiss(); }}>
          <Puzzle size={15} /><span className="truncate">{label}</span>
          <span className="ml-auto truncate text-xs text-muted">{tab.target.instanceId ?? tab.target.app.server}</span></button>)}
        {!!filtered?.length && <p className="text-xs text-muted">{t("entry")}</p>}
        {filtered?.map(app => <button type="button" key={app.tool} className={item} disabled={!!pending} onClick={() => void launch(app)}>
          <Puzzle size={15} /><span className="min-w-0"><span className="block truncate">{app.entry!.title}</span>
          <span className="block truncate text-xs text-muted">{app.server} · {app.entry!.name}()</span></span></button>)}
        {error ? <div role="alert" className="flex items-center gap-2 text-xs text-red">{error}
          <button className={control} type="button" onClick={() => setAttempt(n => n + 1)}>{t("retryCatalog")}</button></div>
          : (pending || !entries) ? <p role="status">{pending ? t("entryLoading", { label: pending }) : t("loading")}</p>
          : !recent.length && !filtered?.length && <p className="text-sm text-muted">{t(search ? "noMatch" : "emptyPicker")}</p>}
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
