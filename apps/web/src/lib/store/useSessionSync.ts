import { useCallback, useEffect, useRef, useState } from "react";
import { currentLocale } from "../../i18n/provider";
import { createTaskRefresh } from "../taskActivity";
import { BASE } from "../api/core";
import type { SessionMeta } from "../types";

// The personal sidebar displays the default project. Project grouping is a
// client-side folder filter and never changes this request's authority.
const project = "default";
const endpoint = `${BASE}/sessions?project_slug=${project}`;
export type SessionSync = "idle" | "reading" | "failed" | "denied" | "ready";

async function read(probe: boolean, controller: AbortController) {
  const timeout = window.setTimeout(() => controller.abort(), 15_000);
  try {
    const response = await fetch(endpoint, {
      method: probe ? "HEAD" : "GET", signal: controller.signal, cache: "no-store",
      headers: { "X-Ginno-Language": currentLocale() },
    });
    if (!response.ok) throw Object.assign(new Error(response.statusText), { status: response.status });
    const version = response.headers.get("X-Session-Index");
    if (probe && !version) throw new Error("Missing session index version");
    if (probe) return { version, rows: null };
    const rows: SessionMeta[] = await response.json();
    if (!Array.isArray(rows) || rows.some(row => !row?.id || (row.project_slug && row.project_slug !== project))) {
      throw new Error("Invalid session snapshot");
    }
    return { version, rows: Array.from(new Map(rows.map(row => [row.id, row])).values()) };
  } finally {
    window.clearTimeout(timeout);
  }
}

export function useSessionSync(apply: (rows: SessionMeta[]) => void, revision: { current: number }) {
  const [sync, setSync] = useState<SessionSync>("idle");
  const request = useRef<(probe?: boolean) => Promise<void>>(async () => {});
  const reloadSessions = useCallback(() => request.current(), []);
  // The home race refreshes more frequently than the sidebar. Share the
  // in-flight read and probe the index before downloading rows there too.
  const probeSessions = useCallback(() => request.current(true), []);
  useEffect(() => {
    let disposed = false, dirty = false, blocked = false;
    let version: string | null = null;
    let current: Promise<void> | undefined;
    let controller: AbortController | undefined;
    let feedback: number | undefined, retry: number | undefined;
    let wake: (() => void) | undefined;
    async function run(probe: boolean) {
      let failures = 0, visible = blocked;
      blocked = false;
      window.clearTimeout(feedback);
      if (visible) setSync("reading");
      else feedback = window.setTimeout(() => { visible = true; setSync("reading"); }, 1000);
      while (!disposed) {
        dirty = false;
        const before = revision.current;
        controller = new AbortController();
        try {
          const snapshot = await read(probe, controller);
          if (disposed) return;
          if (probe && (dirty || snapshot.version !== version)) {
            probe = false;
            continue;
          }
          if (snapshot.rows) {
            // Never commit even one frame or unread projection from a raced read.
            if (dirty || revision.current !== before) continue;
            apply(snapshot.rows);
            version = snapshot.version;
          }
          window.clearTimeout(feedback);
          setSync(visible ? "ready" : "idle");
          if (visible) feedback = window.setTimeout(() => setSync("idle"), 1500);
          return;
        } catch (error) {
          if (disposed) return;
          const status = (error as { status?: number }).status;
          const denied = status === 401 || status === 403 || status === 404 || status === 410;
          if (denied || failures >= 2) {
            blocked = true;
            window.clearTimeout(feedback);
            setSync(denied ? "denied" : "failed");
            return;
          }
          await new Promise<void>(resolve => {
            wake = resolve;
            retry = window.setTimeout(resolve, 500 * 2 ** failures++);
          });
          if (dirty) probe = false;
        }
      }
    }
    request.current = (probe = false) => {
      if (current) {
        if (!probe) dirty = true;
        return current;
      }
      if (probe && blocked) return Promise.resolve();
      current = run(probe).finally(() => { current = undefined; });
      return current;
    };
    const resume = () => { if (!document.hidden) void reloadSessions(); };
    window.addEventListener("online", resume);
    document.addEventListener("visibilitychange", resume);
    const check = () => document.hidden ? Promise.resolve() : request.current(true);
    const activity = createTaskRefresh(check);
    activity.start();
    const timer = window.setInterval(check, 10_000);
    return () => {
      disposed = true;
      activity.stop();
      controller?.abort();
      window.clearInterval(timer);
      window.clearTimeout(feedback);
      window.clearTimeout(retry);
      wake?.();
      window.removeEventListener("online", resume);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [apply, revision, reloadSessions]);
  return { sync, reloadSessions, probeSessions };
}
