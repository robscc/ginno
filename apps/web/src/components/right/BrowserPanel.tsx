"use client";

import { useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft, ArrowRight, Home, Plus, RotateCw, Square, X } from "lucide-react";
import { invoke } from "@tauri-apps/api/core";
import { locales } from "@/i18n/config";
import { currentLocale, setLocale } from "@/i18n/provider";
import { useGinno } from "@/lib/store";

import { BROWSER_CHOICE, readBrowserSettings, type BrowserSettings } from "@/lib/browserPreferences";
import { disposeBrowserSpaces, MAX_BROWSER_TABS, readBrowserTabs, saveBrowserTabs, savedPage, type SavedPage } from "@/lib/browserTabs";
import { pendingBrowserReturn, registerVisibleTab, subscribeBrowserReturn } from "@/lib/embeddedBrowser";
import { visibleRect } from "@/components/chat/mcpApps/dingdocs";

import styles from "./BrowserPanel.module.css";

type Tab = {
  saved?: SavedPage; sleeping?: boolean;
  id: number; title?: string; url?: string; loading?: boolean; failed?: boolean;
  back?: boolean; forward?: boolean; agent?: boolean; continuous?: boolean; home?: boolean; epoch?: number;
};
type Space = { tabs: Tab[]; active: number };
type Op = "preview" | "layout" | "hide" | "close" | "take" | "give" | "navigate" | "back" | "forward" | "reload" | "home" | "stop" | "finish";
const spaces = new Map<string, Space>();
let nextId = 0, sequence = 0;
const listeners = new Set<() => void>();
let revision = 0;
function changed() {
  revision++;
  listeners.forEach(listener => listener());
}
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
function saveSpace(sid: string, next: Space) {
  if (next.tabs.length) spaces.set(sid, next);
  else {
    colors.delete(sid);
    spaces.delete(sid);
    disposeBrowserSpaces.delete(sid);
  }
  changed();
  return saveBrowserTabs(sid, next.tabs.map(p => p.saved ?? {}), next.tabs.findIndex(p => p.id === next.active));
}
// Keep colors stable when another chat closes. Reuse a slot only once the
// theme palette is full. The label and tooltip always identify the owner.
const colors = new Map<string, number>();
function reserveColor(sid: string) {
  const used = new Set(colors.values());
  colors.set(sid, [1, 2, 3, 4, 5].find(slot => !used.has(slot)) ?? (colors.size % 5) + 1);
}
const tabAction = "ui-action-icon shrink-0 rounded-md text-muted hover:bg-txt/10 hover:text-txt focus-visible:outline-offset-[-2px] motion-safe:transition-colors";
const icon = "ui-action-icon shrink-0 rounded-md text-muted hover:bg-card2 hover:text-txt disabled:opacity-40 motion-safe:transition-colors";

type Indicator = { request?: string; background: boolean; status: string; take: string; accent: number[] };
function send(session: string, tab: number, action: Op, rect?: number[], url?: string, epoch?: number, indicator?: Indicator, shareLogin = false) {
  // Read the effective language at dispatch, including auto and settings-window
  // changes. Restarting the layout effect would hide the page and revoke control.
  return invoke<Tab>("cef_view", { request: {
    action, session, tab, rect, url, epoch, indicator, seq: ++sequence, shareLogin, locale: currentLocale(),
  } });
}

function atCapacity() {
  let count = 0;
  for (const space of spaces.values()) count += space.tabs.filter(tab => !tab.sleeping).length;
  return count >= MAX_BROWSER_TABS;
}

function spaceFor(session: string) {
  let space = spaces.get(session);
  if (!space) {
    if (atCapacity()) return { tabs: [], active: 0 };
    const snapshot = readBrowserTabs(session);
    const active = snapshot?.active ?? 0;
    const tabs: Tab[] = snapshot ? snapshot.tabs.map((saved, index) => ({
      id: ++nextId, saved, sleeping: index !== active,
    })) : [{ id: ++nextId }];
    space = { tabs, active: tabs[active].id };
    reserveColor(session);
    spaces.set(session, space);
    disposeBrowserSpaces.set(session, () => {
      const old = spaces.get(session);
      colors.delete(session);
      spaces.delete(session);
      changed();
      for (const page of old?.tabs ?? []) {
        if (!page.sleeping) void send(session, page.id, "close").catch(() => undefined);
      }
    });
  }
  return space;
}

type PanelProps = { visible: boolean; setWidth: (width: number) => void; openSession: (sid: string) => void };
export function BrowserPanel(props: PanelProps) {
  const t = useTranslations("right.cefLab");
  const { activeSessionId, setActiveSession, sessions } = useGinno();
  // Only the isolated experiment supplies these two empty chat sessions.
  useLayoutEffect(() => {
    if (process.env.NEXT_PUBLIC_GINNO_CEF_LAB === "1" && !activeSessionId && sessions.length && "__GINNO_CEF_SMOKE__" in window) setActiveSession(sessions[0].id);
  }, [activeSessionId, sessions, setActiveSession]);
  if (!activeSessionId) return <p className="p-3 text-body text-muted">{t("noSession")}</p>;
  return <ChatBrowser key={activeSessionId} chat={activeSessionId} {...props} />;
}

// A chat switch restores its own last tab. A title click changes only the
// displayed owner. Policy, persistence and every native request follow that owner.
function ChatBrowser({ chat, ...props }: PanelProps & { chat: string }) {
  const { sessions } = useGinno();
  const [owner, setOwner] = useState(chat);
  useSyncExternalStore(subscribe, () => revision, () => 0);
  useLayoutEffect(() => {
    if (props.visible && !spaces.has(chat) && !atCapacity()) {
      spaceFor(chat);
      changed();
    }
  }, [chat, props.visible]);
  useLayoutEffect(() => {
    const reveal = (event: Event) => {
      if ((event as CustomEvent<string>).detail === chat) setOwner(chat);
    };
    window.addEventListener("ginno:reveal-browser", reveal);
    return () => window.removeEventListener("ginno:reveal-browser", reveal);
  }, [chat]);
  const session = spaces.has(owner) && sessions.some(s => s.id === owner) ? owner : chat;
  useLayoutEffect(() => {
    if (session !== owner) setOwner(session);
  }, [session, owner]);
  return <SessionBrowser {...props} key={session} session={session} chat={chat} setOwner={setOwner} />;
}

function SessionBrowser({ session, chat, setOwner, openSession, visible, setWidth }: PanelProps & {
  session: string; chat: string; setOwner: (sid: string) => void;
}) {
  const t = useTranslations("right.cefLab");
  const { setActiveSession, sessions } = useGinno();
  const preview = chat !== session;
  const [policy, setPolicy] = useState<BrowserSettings>();
  const selected = !preview && policy?.enabled && policy.effective === "embedded" && policy.embedded;
  useLayoutEffect(() => {
    let active = true;
    let version = 0;
    const apply = (settings: BrowserSettings) => {
      setPolicy(settings);
      if (preview && !settings.embedded) setOwner(chat);
    };
    const sync = () => {
      const n = ++version;
      readBrowserSettings(session).then(value => {
        if (active && version === n) apply(value);
      }).catch(() => { if (active && version === n) { setPolicy(undefined); setProblem("error"); if (preview) setOwner(chat); } });
    };
    const saved = (event: Event) => {
      const { sid, settings } = (event as CustomEvent).detail;
      if (sid === session) { version++; apply(settings); }
    };
    window.addEventListener(BROWSER_CHOICE, saved);
    window.addEventListener("focus", sync);
    sync();
    return () => {
      active = false;
      window.removeEventListener(BROWSER_CHOICE, saved);
      window.removeEventListener("focus", sync);
    };
  }, [session, preview, chat, setOwner]);
  const space = spaces.get(session) ?? { tabs: [], active: 0 };
  const tab: Tab = space.tabs.find(p => p.id === space.active) ?? { id: 0 };
  const [editing, edit] = useState<string>();
  const [problem, setProblem] = useState<"error" | "invalid" | "limit">();
  const [saveFailed, setSaveFailed] = useState(false);
  // Store settled locations and changes to tab order immediately. App shutdown
  // is not guaranteed to wait for a final WK pagehide or asynchronous IPC call.
  const persist = (next: Space) => {
    setSaveFailed(!saveBrowserTabs(session, next.tabs.map(p => p.saved ?? {}),
      next.tabs.findIndex(p => p.id === next.active)));
  };
  const surface = useRef<HTMLDivElement>(null);
  const tabId = tab.id;
  const waiting = useSyncExternalStore(subscribeBrowserReturn,
    () => pendingBrowserReturn(session, tabId, policy?.revision), () => undefined);
  // Only the standalone postcard demo has a scripted task without chat.
  const demo = process.env.NEXT_PUBLIC_GINNO_CEF_LAB === "1" && typeof window !== "undefined"
    && "__GINNO_HANDOFF_DEMO__" in window;
  const showAction = (!preview && !!tab.agent) || !!(visible && selected && (waiting || demo));
  // Switches never transfer page control to the newly selected backend.
  useLayoutEffect(() => {
    if (!preview && !selected && tab.agent) void send(session, tabId, "take").catch(() => setProblem("error"));
  }, [preview, selected, session, tab.agent, tabId]);
  const activeTab = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (visible) activeTab.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [tabId, visible, showAction, policy?.embedded]);
  const select = (next: Space, sid = session, jump = false) => {
    const active = next.tabs.find(p => p.id === next.active);
    if (active?.sleeping) {
      if (atCapacity()) return setProblem("limit");
      next = { ...next, tabs: next.tabs.map(p => p === active ? { ...p, sleeping: false } : p) };
    }
    setSaveFailed(!saveSpace(sid, next));
    setOwner(sid);
    edit(undefined);
    setProblem(undefined);
    if (jump) openSession(sid);
  };
  // Chromium is a native sibling above the web UI. Give the host the same labels
  // and accent rather than drawing a DOM overlay behind the browser.
  const indicator = (op: Op) => op === "give" ? {
    background: !!policy?.background, status: t("controlling"), take: t("take"),
    accent: getComputedStyle(document.documentElement).getPropertyValue("--accent").trim().split(/\s+/).map(Number),
  } : undefined;
  useLayoutEffect(() => {
    if (!visible || !selected || !policy || !tabId || !tab.epoch || tab.loading || tab.failed || !tab.url) return;
    const epoch = tab.epoch;
    const skin = indicator("give")!;
    return registerVisibleTab({ sid: session, revision: policy.revision, id: tabId, epoch,
      give: async request => {
        if (!surface.current || !visibleRect(surface.current) || tab.agent) throw new Error("inactive");
        const reply = await send(session, tabId, "give", undefined, undefined, epoch, { ...skin, request });
        if (!reply.agent || (request && !reply.continuous) || reply.id !== tabId || !reply.epoch) throw new Error("stale");
        return () => { void send(session, tabId, "take", undefined, undefined, reply.epoch).catch(() => undefined); };
      },
    });
  // The transfer is pinned to one native document and browser preference revision.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, selected, visible, tabId, tab.epoch, tab.url, tab.agent, tab.loading, tab.failed, policy?.revision, t]);
  const control = async (op: Op, url?: string) => {
    try {
      const accepted = await send(session, tabId, op, undefined, url, op === "give" ? tab.epoch : undefined, indicator(op));
      // Keep a typed document address if a sign-in redirect happens before
      // the next layout response. Never persist the contents of the input.
      const latest = spaces.get(session);
      const page = op === "home" ? {} : op === "navigate" ? savedPage(url) : undefined;
      if (page && accepted?.id === tabId && latest?.active === tabId) {
        const next = { ...latest, tabs: latest.tabs.map(p => p.id === tabId ? { ...p, saved: page } : p) };
        spaces.set(session, next);
        persist(next);
        changed();
      }
      setProblem(undefined);
      edit(undefined);
    } catch { setProblem(op === "navigate" ? "invalid" : "error"); }
  };
  const add = () => {
    const own = spaces.get(chat);
    if (atCapacity() || (own && own.tabs.length >= MAX_BROWSER_TABS)) return setProblem("limit");
    if (!own) return select(spaceFor(chat), chat);
    const id = ++nextId;
    select({ tabs: [...own.tabs, { id }], active: id }, chat);
  };
  const remove = async (id: number, sid = session) => {
    try {
      const page = spaces.get(sid)?.tabs.find(p => p.id === id);
      if (!page) return;
      if (!page.sleeping) await send(sid, id, "close");
      const latest = spaces.get(sid);
      if (!latest?.tabs.some(p => p.id === id)) return;
      const tabs = latest.tabs.filter(p => p.id !== id);
      const active = latest.active === id ? (tabs.find(p => !p.sleeping) ?? tabs[0])?.id : latest.active;
      setSaveFailed(!saveSpace(sid, { tabs: tabs.map(p => p.id === active && p.sleeping ? { ...p, sleeping: false } : p), active: active ?? 0 }));
      if (sid === session && id === tabId) edit(undefined);
    } catch { setProblem("error"); }
  };
  useLayoutEffect(() => {
    const el = surface.current;
    if (!el || !tabId || !policy?.embedded) return;
    const smoke = process.env.NEXT_PUBLIC_GINNO_CEF_LAB === "1" && "__GINNO_CEF_SMOKE__" in window;
    let done = false, busy = false, last = 0, previous = "";
    const hide = () => void send(session, tabId, "hide").catch(() => undefined);
    const visibility = () => { if (!smoke && document.hidden) hide(); };
    const tick = async () => {
      if (done || busy) return;
      let rect = visible ? visibleRect(el) : undefined;
      if (smoke && visible && document.hidden) {
        const b = el.getBoundingClientRect();
        if (b.width >= 80 && b.height >= 60) {
          rect = [Math.ceil(b.left), Math.ceil(b.top), Math.floor(b.right) - Math.ceil(b.left),
            Math.floor(b.bottom) - Math.ceil(b.top), innerWidth, innerHeight];
        }
      }
      const key = String(rect);
      if (!smoke && key === previous && performance.now() - last < 350) return;
      previous = key;
      last = performance.now();
      busy = true;
      try {
        const prior = spaces.get(session)?.tabs.find(p => p.id === tabId);
        if (!prior) return;
        const initial = rect && !prior.epoch ? prior.saved?.url : undefined;
        const info = await send(session, tabId, rect ? (preview ? "preview" : "layout") : "hide", rect, initial, undefined, undefined, policy.share_login);
        if (done || info.id !== tabId) return;
        const current = spaces.get(session);
        if (current?.active !== tabId || current.tabs.find(p => p.id === tabId) !== prior) return;
        const { saved, sleeping: _sleeping, ...live } = prior;
        if (JSON.stringify(info) !== JSON.stringify(live)) {
          const destination = info.failed ? undefined : savedPage(info.url, info.title);
          const keep = info.loading && info.url === "about:blank" ? saved : destination ?? saved;
          const next = { ...current, tabs: current.tabs.map(p => p.id === tabId ? { ...info, saved: keep } : p) };
          spaces.set(session, next);
          if ((!saved && keep) || saved?.url !== keep?.url || saved?.title !== keep?.title) persist(next);
          changed();
        }
        setProblem(p => p === "error" ? undefined : p);
        // Smoke instructions come from the isolated host only in its hidden mode.
        if (process.env.NEXT_PUBLIC_GINNO_CEF_LAB !== "1" || !smoke || info.loading) return;
        const task = await fetch("/__lab/step", { cache: "no-store" }).then(r => r.json());
        if (done) return;
        if (!info.home && task.op !== "finish") return;
        if (task.op === "preview") {
          if (!preview && spaces.has(task.session)) setOwner(task.session);
          return;
        }
        if (preview) { setOwner(chat); return; }
        if (task.op === "give" && !selected) return;
        if (task.session !== session) { setActiveSession(task.session); return; }
        if (task.op === "locale" && locales.includes(task.value)) {
          if (currentLocale() !== task.value) await setLocale(task.value);
          return;
        }
        if (task.width) setWidth(task.width);
        if (task.op === "new" && current.tabs.length === 1) {
          const id = ++nextId;
          select({ tabs: [...current.tabs, { id }], active: id });
        } else if (task.op === "first" && tabId !== current.tabs[0].id) {
          select({ ...current, active: current.tabs[0].id });
        } else if (task.op === "close" && current.tabs.length === 2) {
          await remove(current.tabs[1].id);
        } else if (task.op === "finish" || task.op === "navigate" || task.op === "back" || task.op === "forward" || task.op === "reload" ||
          ((task.op === "give" || task.op === "continuous") && !info.agent && selected) || (task.op === "take" && info.agent)) {
          if (task.op === "continuous") {
            await send(session, tabId, "give", undefined, undefined, info.epoch, { ...indicator("give")!, request: task.request });
          } else if (task.epoch === undefined || task.epoch === info.epoch) {
            await send(session, tabId, task.op, undefined, task.url, info.epoch, indicator(task.op));
          }
        }
      } catch { if (!done) setProblem("error"); } finally { busy = false; }
    };
    const timer = window.setInterval(tick, smoke ? 90 : 48);
    void tick();
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", hide);
    return () => {
      done = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", hide);
      hide();
    };
  // Changes in tab metadata must not restart ownership or terminate the active lease.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, preview, visible, tabId, setWidth, setActiveSession, policy?.revision, policy?.embedded]);

  if (process.env.NEXT_PUBLIC_GINNO_CEF_LAB !== "1" && (!policy || !policy.embedded)) {
    return <p role="status" className="p-3 text-body text-muted">{t(policy || problem ? "error" : "connecting")}</p>;
  }
  // Closing the last tab releases its native slot for other chats. Do not
  // allocate a replacement until the user opens a tab or returns to this pane.
  const names = new Map(sessions.map(row => [row.id, row.title?.trim() || t("untitledChat")]));
  const pages = Array.from(spaces).flatMap(([sid, group]) => {
    const name = names.get(sid);
    return name ? group.tabs.map(p => ({ p, sid, group, name })) : [];
  }).sort((a, b) => a.p.id - b.p.id);
  if (!tabId && !pages.length) return <>
    <div className="flex flex-1 flex-col items-center justify-center gap-2 p-3 text-body text-muted">
      {atCapacity() && <p role="status">{t("limit")}</p>}
      <button type="button" className="flex items-center gap-1 rounded-md px-2 py-1 hover:bg-card2" onClick={add}>
        <Plus size={16} />{t("newTab")}
      </button>
    </div>
  </>;
  const title = (item: Tab) => item.home ? t("start") : item.title || (!item.url && item.saved?.title) || item.url || item.saved?.url || t("newTab");
  const nav = (op: "back" | "forward" | "home" | "reload" | "stop", graphic: React.ReactNode, disabled = false) => (
    <button type="button" className={icon} title={t(op)} aria-label={t(op)} disabled={disabled}
      onClick={() => void control(op)}>{graphic}</button>
  );
  return <>
    <div data-browser-strip="" className="flex min-w-0 shrink-0 items-center gap-1 px-2 pb-1.5 pt-2 text-body">
      <div className="flex min-w-0 flex-initial gap-1 overflow-x-auto overscroll-x-contain">
        {pages.map(({ p, sid, group, name }) => <div key={p.id} ref={p.id === tabId ? activeTab : undefined}
          className={`${styles.tab} flex w-48 min-w-[min(8rem,100%)] max-w-full items-stretch rounded-md motion-safe:transition-colors ${p.id === tabId
            ? "bg-accent/10 text-txt ring-1 ring-inset ring-accent/40 hover:bg-accent/[0.18]"
            : "text-muted hover:bg-txt/[0.07] hover:text-txt"}`}>
          <button type="button"
            className="min-w-0 flex-1 truncate rounded-md px-2 py-1 text-left aria-pressed:font-medium focus-visible:outline-offset-[-2px]"
            title={title(p)} aria-pressed={p.id === tabId}
            onClick={() => select({ ...group, active: p.id }, sid)}>{title(p)}</button>
          <button type="button" className={styles.owner} data-browser-owner={sid}
            title={t("openOwner", { name, id: sid.slice(0, 6) })}
            aria-label={t("openOwner", { name, id: sid.slice(0, 6) })}
            onClick={() => select({ ...group, active: p.id }, sid, true)}>
            <span className="size-2 shrink-0 rounded-full" style={{ backgroundColor: `var(--chart-${colors.get(sid)})` }} />
            <span className="truncate text-meta">{name}</span>
          </button>
          <button type="button" className={tabAction} aria-label={t("close", { title: title(p) })}
            onClick={() => void remove(p.id, sid)}><X size={13} /></button>
        </div>)}
      </div>
      <button type="button" className={tabAction} title={t("addToChat", { name: names.get(chat) ?? t("untitledChat") })} aria-label={t("newTab")} onClick={add}><Plus size={16} /></button>
      {showAction && <button type="button" data-browser-action={tab.agent ? "take" : "return"}
        disabled={!tab.agent && (!tab.url || tab.failed || tab.loading)}
        className="ui-action ml-auto shrink-0 whitespace-nowrap rounded-md bg-violet/10 px-2 text-body font-medium text-violet hover:bg-violet/15 disabled:opacity-40 motion-safe:transition-colors"
        onClick={event => {
          if (!event.isTrusted) return;
          if (tab.agent) void control("take");
          else if (waiting && pendingBrowserReturn(session, tabId, policy?.revision) === waiting) {
            waiting.resume(event.nativeEvent);
          } else if (demo) void control("give");
        }}>
        {t(tab.agent ? "take" : demo ? "give" : "returnTab")}
      </button>}
    </div>
    {!tabId ? <p role="status" className="p-3 text-body text-muted">{t(problem ?? (atCapacity() ? "limit" : "newTab"))}</p> : <>
    <form className="flex shrink-0 items-center gap-0.5 border-b border-line px-2 pb-2" onSubmit={e => {
      e.preventDefault();
      const raw = editing?.trim();
      if (raw) void control("navigate", /^[a-z][a-z\d+.\-]*:/i.test(raw) ? raw : `https://${raw}`);
    }}>
      {nav("back", <ArrowLeft size={14} />, !tab.back)}
      {nav("forward", <ArrowRight size={14} />, !tab.forward)}
      {tab.loading ? nav("stop", <Square size={13} />) : nav("reload", <RotateCw size={14} />)}
      {nav("home", <Home size={14} />)}
      <input aria-label={t("address")} className="ml-1 min-w-0 flex-1 rounded-md border border-line bg-card px-2 py-1 text-body text-txt focus:border-accent/60"
        autoComplete="off" spellCheck={false} dir="ltr" placeholder={t("address")} value={editing ?? (tab.home ? "" : tab.url || tab.saved?.url || "")}
        onFocus={e => e.currentTarget.select()} onChange={e => edit(e.target.value)} onBlur={() => edit(undefined)}
        onKeyDown={e => { if (e.key === "Escape") { e.stopPropagation(); edit(undefined); e.currentTarget.blur(); } }} />
    </form>
    <div role="status" className="shrink-0 px-3 py-1 text-meta text-muted">
      {preview && !problem && !tab.failed && !saveFailed ? <span className="block truncate">{t("preview", { name: names.get(session) ?? t("untitledChat") })}</span> : t(problem ?? (tab.failed ? "failed" : saveFailed ? "saveFailed" : tab.agent ? (tab.continuous ? "continuous" : "automated") : !selected ? "notSelected" : tab.url === "about:blank" ? "empty" : "manual"))}
    </div>
    <div className="min-h-0 flex-1" data-cef-lab="" ref={surface} />
    </>}
  </>;
}
