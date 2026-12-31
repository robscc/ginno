/** WK workspace preferences, separate from the temporary CEF cookie store. */
export const MAX_BROWSER_TABS = 12;
const prefix = "ginno-browser-tabs:v1:";
const lastPane = "ginno-browser-last-pane:v1";
const localId = /^[0-9a-f]{32}$/i;

export type SavedPage = { url?: string; title?: string };
type Snapshot = { tabs: SavedPage[]; active: number };

// Keep document routes, never restore a login challenge or a one-time link.
// Allow only navigation parameters. Discard fragments containing parameters.
const routeKeys = /^(?:id|docId|fileId|nodeId|spaceId|pageId|viewId|sheet|tab|page|p|view|section|lang|q|query|search|v|t)$/i;
const transientPath = /(?:^|\/)(?:oauth2?|authorize|callback|signin|login|logout|signout|sso|reset[-_]?password|magic[-_]?link|verify|token)(?:[.\/]|$)/i;
const secretParam = /(?:token|password|secret|signature|credential|authorization|ticket|session|^code$|^key$|^auth$|^sig$|^jwt$|^samlresponse$)/i;

export function savedPage(address?: string, title?: string): SavedPage | undefined {
  if (address === "about:blank") return {};
  if (!address || address.length > 4096 || !/^https:\/\//i.test(address) || /[\\\p{Cc}]/u.test(address)) return;
  try {
    const url = new URL(address);
    if (url.protocol !== "https:" || !url.hostname || url.username || url.password) return;
    const path = decodeURIComponent(url.pathname);
    if (transientPath.test(path) || /^(?:login|auth|sso)\./i.test(url.hostname)) return;
    const query = new URLSearchParams();
    for (const [key, value] of url.searchParams) {
      if (secretParam.test(key)) return;
      if (routeKeys.test(key) && value.length <= 256 && !value.includes("://")) query.append(key, value);
    }
    url.search = query.toString();
    const hash = decodeURIComponent(url.hash.slice(1));
    if (/[?=&]/.test(hash) || transientPath.test(hash) || hash.length > 512) url.hash = "";
    const clean = url.href;
    if (clean.length > 4096) return;
    // A fallback title is sometimes the complete (unfiltered) URL.
    const caption = typeof title === "string" && !/:\/\//.test(title) && url.href === new URL(address).href
      ? title.slice(0, 256) : undefined;
    return caption ? { url: clean, title: caption } : { url: clean };
  } catch { return; }
}

export function readBrowserTabs(sid: string): Snapshot | undefined {
  if (!localId.test(sid)) return;
  try {
    const raw = localStorage.getItem(prefix + sid);
    if (!raw || raw.length > 100_000) return;
    const data = JSON.parse(raw);
    if (!Array.isArray(data?.tabs) || !data.tabs.length || data.tabs.length > MAX_BROWSER_TABS) return;
    const tabs = data.tabs.map((tab: SavedPage | null) => savedPage(tab?.url, tab?.title) ?? {});
    const active = Number.isInteger(data.active) && data.active >= 0 && data.active < tabs.length ? data.active : 0;
    return { tabs, active };
  } catch { return; }
}

export function saveBrowserTabs(sid: string, pages: SavedPage[], active: number): boolean {
  if (!localId.test(sid) || pages.length > MAX_BROWSER_TABS) return false;
  try {
    if (!pages.length) localStorage.removeItem(prefix + sid);
    else {
      // Do not serialize a live tab, tab ID, document generation or agent authority.
      const tabs = pages.map(page => savedPage(page.url, page.title) ?? {});
      localStorage.setItem(prefix + sid, JSON.stringify({ tabs, active }));
    }
    return true;
  } catch { return false; }
}

export function rememberBrowserPane(sid: string, browser: boolean) {
  try {
    if (browser && localId.test(sid)) localStorage.setItem(lastPane, sid);
    else localStorage.removeItem(lastPane);
  } catch { /* Browsing still works with storage unavailable. */ }
}

export function shouldResumeBrowser(sid: string) {
  try { return localStorage.getItem(lastPane) === sid && !!readBrowserTabs(sid); }
  catch { return false; }
}

// A session's native pages outlive the React panel. Close them on confirmed
// deletion even when a different conversation is now visible.
export const disposeBrowserSpaces = new Map<string, () => void>();

export function forgetBrowserTabs(ids: Iterable<string>) {
  for (const sid of ids) {
    disposeBrowserSpaces.get(sid)?.();
    disposeBrowserSpaces.delete(sid);
    saveBrowserTabs(sid, [], 0);
    try {
      if (localStorage.getItem(lastPane) === sid) localStorage.removeItem(lastPane);
    } catch { /* Storage may be disabled. */ }
  }
}
