export type PageDraft = { text: string; version?: string; path?: string };

const inMemory = new Map<string, PageDraft>();

export function draftKey(vault: string | undefined, path: string) {
  return vault && path ? `ginno:kb-draft:${vault}:${path}` : "";
}

export function readDraft(key: string): PageDraft | undefined {
  if (!key) return;
  if (inMemory.has(key)) return inMemory.get(key);
  // A window's own edit takes precedence over the last draft from another window.
  for (const storage of ["sessionStorage", "localStorage"] as const) {
    try {
      const value = JSON.parse(window[storage].getItem(key) ?? "null");
      if (value && typeof value.text === "string"
        && (value.version === undefined || typeof value.version === "string")
        && (value.path === undefined || typeof value.path === "string")) return value;
    } catch { /* storage unavailable or an invalid draft */ }
  }
}

export function stashDraft(key: string, draft: PageDraft) {
  if (!key) return false;
  inMemory.set(key, draft);
  const raw = JSON.stringify(draft);
  try { sessionStorage.setItem(key, raw); } catch { /* current-window fallback */ }
  try { localStorage.setItem(key, raw); return true; } catch { return false; }
}

export function clearDraft(key: string, draft: PageDraft) {
  if (!key) return;
  const raw = JSON.stringify(draft);
  if (JSON.stringify(inMemory.get(key)) === raw) inMemory.delete(key);
  for (const storage of ["sessionStorage", "localStorage"] as const) {
    try {
      if (window[storage].getItem(key) === raw) window[storage].removeItem(key);
    } catch { /* another window or a newer edit may still own a draft */ }
  }
}
