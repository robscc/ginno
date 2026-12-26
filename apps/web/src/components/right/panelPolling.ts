"use client";

import { createContext, useEffect, useSyncExternalStore } from "react";

function subscribeVisibility(change: () => void) {
  document.addEventListener("visibilitychange", change);
  return () => document.removeEventListener("visibilitychange", change);
}

const pageVisible = () => !document.hidden;
const serverVisible = () => false;
export function usePageVisible() {
  return useSyncExternalStore(subscribeVisibility, pageVisible, serverVisible);
}

// Keep mounted panels (including focused inputs and undo state) intact.
export const PanelVisible = createContext(true);

export function startPanelCatchup(visible: boolean, reload: (mode: "poll") => Promise<void>) {
  if (visible) void reload("poll");
}

export function startPanelTimer(visible: boolean, active: boolean, reload: (mode: "poll") => Promise<void>) {
  if (!visible || !active) return () => {};
  const timer = setInterval(() => void reload("poll"), 1500);
  return () => clearInterval(timer);
}

export function usePanelPoll(visible: boolean, active: boolean, reload: (mode: "poll") => Promise<void>) {
  // A new snapshot can itself change `active`. Only visibility warrants a catch-up.
  useEffect(() => startPanelCatchup(visible, reload), [visible, reload]);
  useEffect(() => startPanelTimer(visible, active, reload), [visible, active, reload]);
}

// Serialize detail reads. An old drawer must never publish into a new visit.
export function pollDetail<T>(read: () => Promise<T>, publish: (value: T) => boolean) {
  let disposed = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  async function tick() {
    if (disposed) return;
    try {
      const result = await read();
      if (disposed || publish(result)) return;
    } catch {
      // Retry transient sidecar failures while the drawer is visible.
    }
    if (!disposed) timer = setTimeout(tick, 1500);
  }
  // Let StrictMode dispose its probe before starting the first request.
  void Promise.resolve().then(tick);
  return () => {
    disposed = true;
    clearTimeout(timer);
  };
}
