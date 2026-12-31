import { BASE, H } from "./api/core";

export type Backend = "embedded" | "extension" | "profile";
export type BrowserChoice = Backend | "auto";
type Choice = { backend: BrowserChoice; reveal: boolean; background: boolean; share_login: boolean; auto_control?: boolean; revision: string };
export type BrowserSettings = Choice & Record<Backend, boolean> & {
  auto: Backend; effective: Backend; enabled: boolean;
};
export const BROWSER_CHOICE = "ginno:browser-choice";

export async function readBrowserSettings(sid: string, change?: Choice): Promise<BrowserSettings> {
  const response = await fetch(`${BASE}/sessions/${encodeURIComponent(sid)}/browser-preferences`, {
    method: "POST", headers: { ...H, "X-Cua-Session": sid }, body: JSON.stringify(change),
  });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

export async function saveBrowserSettings(sid: string, change: Choice) {
  const settings = await readBrowserSettings(sid, change);
  window.dispatchEvent(new CustomEvent(BROWSER_CHOICE, { detail: { sid, settings } }));
  return settings;
}
