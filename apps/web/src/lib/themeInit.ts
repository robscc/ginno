export const THEME_KEY = "ginno-theme";
const SYSTEM_THEME_QUERY = "(prefers-color-scheme: light)";

export type Theme = "light" | "dark";
export type ThemePreference = "system" | Theme;

const listeners = new Set<() => void>();
let sessionPreference: ThemePreference | undefined;

export function readThemePreference(): ThemePreference {
  if (sessionPreference !== undefined) return sessionPreference;
  try {
    const stored = localStorage.getItem(THEME_KEY);
    if (stored === "light" || stored === "dark") return stored;
  } catch {
    // The system preference is still available when storage is disabled.
  }
  return "system";
}

export function resolveTheme(preference: ThemePreference, prefersLight: boolean): Theme {
  if (preference !== "system") return preference;
  return prefersLight ? "light" : "dark";
}

export function subscribeThemePreference(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function setThemePreference(preference: ThemePreference): void {
  sessionPreference = preference;
  try {
    localStorage.setItem(THEME_KEY, preference);
  } catch {
    // Keep the selection for this window even when it cannot be persisted.
  }
  listeners.forEach((listener) => listener());
}

export function watchTheme(): () => void {
  let media: MediaQueryList | undefined;
  try {
    media = window.matchMedia?.(SYSTEM_THEME_QUERY);
  } catch {
    // Default to dark if the WebView cannot report its preference.
  }
  const apply = () => {
    const theme = resolveTheme(readThemePreference(), media?.matches ?? false);
    document.documentElement.classList.toggle("light", theme === "light");
  };
  const syncStorage = (event: StorageEvent) => {
    if (event.key !== THEME_KEY && event.key !== null) return;
    sessionPreference = undefined;
    listeners.forEach((listener) => listener());
  };
  const unsubscribe = subscribeThemePreference(apply);
  media?.addEventListener?.("change", apply);
  window.addEventListener("storage", syncStorage);
  apply();
  return () => {
    unsubscribe();
    media?.removeEventListener?.("change", apply);
    window.removeEventListener("storage", syncStorage);
  };
}
