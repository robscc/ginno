"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, ArrowLeft, ArrowRightLeft, Circle, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { isLegacyPluginEndpoint, listDelegatedPlugins, type DelegatedPlugin } from "@/lib/api/delegatedConnectors";
import { DelegatedInstallDialog, useDelegatedErrorText } from "./DelegatedInstallDialog";
import { DelegatedPluginSettings, type ConnectorActivity, type ConnectorOperation } from "./DelegatedPluginSettings";
import { action, inset, primary } from "./delegatedPresentation";

type PluginStatus = DelegatedPlugin["status"] | "empty";
type Activity = Map<string, ConnectorActivity[]>;

function PluginStatusBadge({ status }: { status: PluginStatus }) {
  const t = useTranslations("conn.delegated");
  return <span className={`inline-flex items-center gap-1 text-[11px] ${status === "online" ? "text-green" : "text-muted"}`}>
    <Circle aria-hidden="true" className="h-2 w-2 fill-current" />{t(`status.${status}`)}
  </span>;
}

export function DelegatedConnector() {
  const t = useTranslations("conn.delegated");
  const conn = useTranslations("conn");
  const [plugins, setPlugins] = useState<DelegatedPlugin[] | null>(null);
  const [listError, setListError] = useState<"listFailed" | "runtimeUpdateRequired" | null>(null);
  const [open, setOpen] = useState(false);
  const [activity, setActivity] = useState<Activity>(() => new Map());
  const request = useRef(0);
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const id = ++request.current;
    try {
      const { plugins: latest } = await listDelegatedPlugins(signal);
      if (!signal?.aborted && id === request.current) {
        setPlugins(latest);
        setListError(null);
      }
      return latest;
    } catch (error) {
      if (!signal?.aborted && id === request.current) setListError(isLegacyPluginEndpoint(error) ? "runtimeUpdateRequired" : "listFailed");
      throw error;
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      await refresh(controller.signal).catch(() => {});
      if (!controller.signal.aborted) timer = setTimeout(() => void poll(), 5000);
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [refresh]);

  const reload = useCallback(() => refresh(), [refresh]);
  const refreshList = useCallback(() => { void reload().catch(() => {}); }, [reload]);
  const connected = plugins?.filter((plugin) => plugin.status === "online").length ?? 0;
  const status = !plugins?.length ? "empty" : connected ? "online"
    : plugins.some((plugin) => plugin.status === "offline") ? "offline" : "unconfigured";
  const summary = listError ? t(listError) : !plugins ? conn("loading") : plugins.length
    ? t("summary", { count: plugins.length, connected }) : t("summaryEmpty");

  return <>
    <article className="rounded-xl border border-line bg-card p-4">
      <div className="flex items-start gap-3">
        <ArrowRightLeft aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-faint" />
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-medium text-txt">{t("title")}</h3>
            {!listError && plugins && <PluginStatusBadge status={status} />}
            <span className="rounded-full border border-line2 px-1.5 py-px text-[10px] text-faint">{conn("kind.builtin")}</span>
          </div>
          <p className="mt-1.5 text-xs leading-relaxed text-faint">{summary}</p>
        </div>
      </div>
      <button className="mt-3 rounded-lg border border-line px-3 py-1.5 text-xs text-txt hover:bg-hover" type="button" aria-label={t("manageLabel")} onClick={() => {
        setOpen(true);
        if (listError) refreshList();
      }}>{t("manage")}</button>
    </article>
    {open && <DelegatedDrawer plugins={plugins} listError={listError} activity={activity}
      onClose={() => setOpen(false)} refresh={refreshList} reload={reload}
      onSaved={(saved) => {
        ++request.current; // A list request started before this save can carry the old revision.
        setPlugins((current) => current?.map((plugin) => plugin.manifest.id === saved.manifest.id ? saved : plugin) ?? [saved]);
        setListError(null);
        refreshList();
      }}
      onActivity={(id, entry) => setActivity((current) => new Map(current).set(id, [entry, ...(current.get(id) ?? [])].slice(0, 30)))} />}
  </>;
}

const views = ["overview", "settings", "activity"] as const;

function DelegatedDrawer({ plugins, listError, activity, onClose, refresh, reload, onSaved, onActivity }: {
  plugins: DelegatedPlugin[] | null;
  listError: "listFailed" | "runtimeUpdateRequired" | null;
  activity: Activity;
  onClose: () => void;
  refresh: () => void;
  reload: () => Promise<DelegatedPlugin[]>;
  onSaved: (plugin: DelegatedPlugin) => void;
  onActivity: (id: string, entry: ConnectorActivity) => void;
}) {
  const t = useTranslations("conn.delegated");
  const conn = useTranslations("conn");
  const errorText = useDelegatedErrorText();
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const listTitle = useRef<HTMLHeadingElement>(null);
  const settingsButtons = useRef(new Map<string, HTMLButtonElement>());
  const [selected, setSelected] = useState<DelegatedPlugin | null>(null);
  const [view, setView] = useState<(typeof views)[number]>("settings");
  const [install, setInstall] = useState<{ update?: DelegatedPlugin } | null>(null);
  const [installed, setInstalled] = useState<"installedHint" | "updatedHint" | null>(null);
  const [returnFocus, setReturnFocus] = useState<{ id: string; waiting: boolean } | null>(null);
  const [busy, setBusy] = useState<ConnectorOperation | null>(null);
  const current = selected && (plugins?.find(({ manifest }) => manifest.id === selected.manifest.id) ?? selected);

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    listTitle.current?.focus();
    return () => element?.close();
  }, []);

  useEffect(() => {
    if (selected) title.current?.focus();
  }, [selected]);

  useEffect(() => {
    if (selected || install || !returnFocus) return;
    const button = settingsButtons.current.get(returnFocus.id);
    if (button) {
      if (!returnFocus.waiting || document.activeElement === listTitle.current) button.focus();
      setReturnFocus(null);
    } else if (!returnFocus.waiting) {
      listTitle.current?.focus();
      setReturnFocus({ ...returnFocus, waiting: true });
    }
  }, [plugins, selected, install, returnFocus]);

  function close() {
    if (busy || install) return;
    dialog.current?.close();
    onClose();
  }

  const entries = current ? activity.get(current.manifest.id) ?? [] : [];
  return <dialog ref={dialog} aria-labelledby="delegated-drawer-title"
    onCancel={(event) => { event.preventDefault(); close(); }}
    className="fixed inset-y-0 left-auto right-0 m-0 h-[100dvh] max-h-none w-[min(640px,94vw)] flex-col border-l border-line2 bg-base p-0 text-txt shadow-2xl backdrop:bg-black/45 open:flex">
    <header className="flex items-center gap-3 border-b border-line px-4 pb-3 pt-4 sm:px-5">
      <span className="grid h-8 w-8 shrink-0 place-items-center rounded-lg border border-violet/30 bg-violet/10 text-violet">
        <ArrowRightLeft aria-hidden="true" className="h-4 w-4" />
      </span>
      <div className="min-w-0 flex-1">
        <h2 ref={title} id="delegated-drawer-title" tabIndex={-1} className="text-sm font-semibold [outline:none] [overflow-wrap:anywhere]">
          {current?.manifest.name ?? t("title")}
        </h2>
        {current && <PluginStatusBadge status={current.status} />}
      </div>
      <button className="shrink-0 rounded-md p-1.5 text-faint hover:bg-hover hover:text-txt aria-disabled:opacity-50" type="button" aria-label={t("close")} aria-disabled={!!busy} onClick={close}>
        <X aria-hidden="true" className="h-3.5 w-3.5" />
      </button>
    </header>
    <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-3 sm:p-5">
      {current ? <>
        <nav aria-label={t("pluginDetail")} className="flex flex-wrap gap-2">
          <button className={action} type="button" aria-disabled={!!busy} onClick={() => {
            if (busy) return;
            setReturnFocus({ id: current.manifest.id, waiting: false });
            setSelected(null);
          }}><ArrowLeft className="mr-1 inline h-4 w-4" aria-hidden="true" />{t("back")}</button>
          {views.map((key) => <button key={key} className={view === key ? primary : action} type="button"
            aria-pressed={view === key} onClick={() => setView(key)}>{conn(`detail.tabs.${key}`)}</button>)}
        </nav>
        {view === "overview" && <section className={inset}>
          <h3 className="text-xs font-medium">{t("overview")}</h3>
          <p className="text-[11.5px] text-muted [overflow-wrap:anywhere]">{current.url}</p>
          <p className="text-xs text-muted [overflow-wrap:anywhere]">{t("commit", { commit: current.commit })}</p>
          <div><PluginStatusBadge status={current.status} /></div>
          <div className="flex flex-wrap gap-2">
            <button className={action} type="button" onClick={() => { setView("settings"); title.current?.focus(); }}>{t("openSettings")}</button>
            <button className={action} type="button" disabled={!!busy} onClick={() => { setInstalled(null); setInstall({ update: current }); }}>{t("updateFromGit")}</button>
          </div>
        </section>}
        <DelegatedPluginSettings key={current.manifest.id} initial={selected ?? current} hidden={view !== "settings"}
          busy={busy} onBusy={setBusy} onSaved={onSaved} reload={reload}
          onActivity={(entry) => onActivity(current.manifest.id, entry)} />
        {view === "activity" && <section className={inset}>
          <h3 className="text-xs font-medium">{t("recentActivity")}</h3>
          <p className="text-xs text-muted">{t("activityScope")}</p>
          <ul className="space-y-2 text-xs">
            {entries.map((entry, index) => <li key={index}>
              {entry.kind === "saved" && entry.mode ? t("activity.saved", { mode: t(`mode.${entry.mode}`) })
                : entry.kind === "testFailed" ? t("activity.testFailed", { error: errorText(entry.error ?? null) })
                  : t("activity.testPassed")}
            </li>)}
            <li>{t("activity.installed")}</li>
          </ul>
        </section>}
      </> : <section className={inset}>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <h3 className="text-[11px] font-semibold tracking-wide text-muted [outline:none]" tabIndex={-1} ref={listTitle}>{t("installedPlugins")}</h3>
          {plugins && <span className="text-xs text-muted">{t("pluginCount", { count: plugins.length })}</span>}
          <button type="button" className={`${primary} ml-auto`} disabled={listError === "runtimeUpdateRequired"} onClick={() => { setInstalled(null); setInstall({}); }}>{t("installFromGit")}</button>
        </div>
        {listError && <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-card px-3 py-2">
          <div role="alert" className="flex min-w-0 items-start gap-2 text-[11.5px] text-muted">
            <AlertCircle aria-hidden="true" className="mt-0.5 h-3.5 w-3.5 shrink-0 text-yellow" />
            <p>{t(listError)}</p>
          </div>
          <button type="button" className={action} onClick={refresh}>{t("retryList")}</button>
        </div>}
        {!listError && <>
          {!plugins && <p role="status" className="text-[11.5px] text-muted">{conn("loading")}</p>}
          {plugins?.length === 0 && <p className="text-[11.5px] text-muted">{t("listEmpty")}</p>}
        </>}
        {plugins?.map((plugin) => <article key={plugin.manifest.id} className="space-y-2 rounded-lg border border-line bg-base p-3">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <h4 className="min-w-0 text-sm font-medium [overflow-wrap:anywhere]">{plugin.manifest.name}</h4>
            <PluginStatusBadge status={plugin.status} />
          </div>
          <p className="font-mono text-xs text-muted [overflow-wrap:anywhere]">{plugin.url}</p>
          <div className="flex flex-wrap gap-2">
            <button ref={(node) => {
                if (node) settingsButtons.current.set(plugin.manifest.id, node);
                else settingsButtons.current.delete(plugin.manifest.id);
              }} type="button" className={action}
              aria-label={t("settingsLabel", { name: plugin.manifest.name })}
              onClick={() => { setSelected(plugin); setView("settings"); }}>{conn("detail.tabs.settings")}</button>
            <button type="button" className={action}
              aria-label={t("updateLabel", { name: plugin.manifest.name })}
              onClick={() => { setInstalled(null); setInstall({ update: plugin }); }}>{t("updateFromGit")}</button>
          </div>
        </article>)}
        {installed && <p role="status" className="text-[11.5px] text-muted">{t(installed)}</p>}
      </section>}
    </div>
    {install && <DelegatedInstallDialog update={install.update} onInstalled={refresh} onClose={(id) => {
      setInstall(null);
      if (id) {
        setSelected(null);
        setInstalled(install.update ? "updatedHint" : "installedHint");
        setReturnFocus({ id, waiting: false });
      }
    }} />}
  </dialog>;
}
