import { useMemo, useRef } from "react";

/** Background and panel polls share pending reads. A mutation or WS event
 * needs a newer snapshot, and supersedes any older outstanding response. */
export function pollingReload<T>(read: () => Promise<T>, apply: (data: T) => void) {
  let pending: Promise<void> | undefined;
  return (mode?: "poll"): Promise<void> => {
    if (mode === "poll" && pending) return pending;
    const request = read().then((data) => {
      if (pending === request) apply(data);
    }).catch(() => {
      // Keep the last good snapshot until the next refresh.
    }).finally(() => {
      if (pending === request) pending = undefined;
    });
    pending = request;
    return request;
  };
}

/** Stable callback for long-lived poll effects; always reads the latest props. */
export function usePollingReload<T>(read: () => Promise<T>, apply: (data: T) => void) {
  const readRef = useRef(read);
  const applyRef = useRef(apply);
  readRef.current = read;
  applyRef.current = apply;
  return useMemo(() => pollingReload(() => readRef.current(), (data) => applyRef.current(data)), []);
}
