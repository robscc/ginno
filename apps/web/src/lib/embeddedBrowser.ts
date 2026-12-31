// The desktop package and the standalone UI fixture share the panel. Only
// the fixture starts on Browser or accepts automated UI instructions.
export const browserLab = process.env.NEXT_PUBLIC_GINNO_CEF_LAB === "1";
export const hasEmbeddedBrowser = browserLab || process.env.NEXT_PUBLIC_GINNO_EMBEDDED_BROWSER === "1";

// A real click in the active chat or its matching return button is required.
// A browser_reveal event only reveals the panel and never enters this path.
type VisibleTab = {
  sid: string; revision: string; id: number; epoch: number;
  give: (request?: string) => Promise<() => void>;
};
let visibleTab: VisibleTab | undefined;

export function registerVisibleTab(tab: VisibleTab) {
  visibleTab = tab;
  return () => { if (visibleTab === tab) visibleTab = undefined; };
}

export async function handOverFromChat(event: Event, sid: string, revision: string,
  target: { request: string } | { tabId: number }, signal: AbortSignal) {
  if (!event.isTrusted || !hasEmbeddedBrowser || ("request" in target && !/^[a-f0-9]{32}$/.test(target.request))
      || signal.aborted || document.hidden) throw new Error("inactive");
  const original = visibleTab?.sid === sid ? visibleTab : undefined;
  if (!original) window.dispatchEvent(new CustomEvent("ginno:reveal-browser", { detail: sid }));
  // A new pane may need its settings and the first native layout. Never
  // queue a delayed grant after the chat has changed or the request expired.
  const end = performance.now() + 6000;
  while (!signal.aborted && !document.hidden && performance.now() < end) {
    const tab = visibleTab;
    if (tab?.sid === sid && tab.revision === revision) {
      if (original && (original.id !== tab.id || original.epoch !== tab.epoch)) break;
      if ("tabId" in target && target.tabId !== tab.id) break;
      const release = await tab.give("request" in target ? target.request : undefined);
      if (!signal.aborted && !document.hidden) return release;
      release();
      break;
    }
    if (original) break;
    await new Promise(resolve => window.setTimeout(resolve, 60));
  }
  throw new Error("tab unavailable");
}

// The toolbar mirrors a mounted browser_handoff card, not general tool activity
// or a previous USER_ACTIVE receipt. Both entry points use the same handler.
type BrowserReturn = {
  sid: string;
  tabId: number;
  revision: string;
  resume: (event: Event) => void;
};
const returns = new Map<string, BrowserReturn>();
const listeners = new Set<() => void>();

export function subscribeBrowserReturn(notify: () => void) {
  listeners.add(notify);
  return () => { listeners.delete(notify); };
}

export function registerBrowserReturn(wait: BrowserReturn) {
  returns.set(wait.sid, wait);
  listeners.forEach(notify => notify());
  return () => {
    if (returns.get(wait.sid) !== wait) return;
    returns.delete(wait.sid);
    listeners.forEach(notify => notify());
  };
}

export function pendingBrowserReturn(sid: string, tabId: number, revision?: string) {
  const wait = returns.get(sid);
  return wait && wait.tabId === tabId && wait.revision === revision ? wait : undefined;
}
