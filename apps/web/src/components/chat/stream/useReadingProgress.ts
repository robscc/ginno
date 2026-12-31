"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MutableRefObject, type RefObject } from "react";
import {
  clearReadingAnchor, getReadingAnchor, persistReadingAnchor, saveReadingAnchor, type ReadingAnchor,
} from "@/lib/sessionReading";
import type { HistoryReadOptions } from "../engine/history";
import type { HistoryTarget } from "@/lib/api/sessions";
import { isReplyPlaceholder, type ChatMsg } from "../streamCore";
import { bookmark, bookmarkTop, continuationTop, needsResume, readingIndex, seenEnd } from "./readingProgress";

const DWELL_MS = 500;

export interface ReadingStatus {
  ready: boolean;
  canConfirm: (sid: string) => boolean;
  unread: boolean;
  clearUnread: (sid: string, fromViewport: boolean) => void;
}

interface Context extends ReadingStatus {
  sessionId?: string;
  rows: ChatMsg[];
  indices: number[];
  rowKeys: string[];
  scrollRef: RefObject<HTMLDivElement | null>;
  stickRef: MutableRefObject<boolean>;
  later: number;
  settled: boolean;
  reveal: (key: string) => boolean;
  loadHistory: (sid: string, target: string, options: HistoryReadOptions) => Promise<HistoryTarget | null>;
}

function foreground(scroll: HTMLElement) {
  return document.visibilityState === "visible" && document.hasFocus() &&
    scroll.clientHeight > 0 && scroll.clientWidth > 0 && !scroll.closest('[inert], [aria-hidden="true"]');
}

function elementFor(scroll: HTMLElement, key: string) {
  return scroll.querySelector<HTMLElement>(`[data-find-row="${CSS.escape(key)}"]`);
}

// TranscriptList is keyed by session. No pending read, timer or temporary
// search result may survive a change of that key.
export function useReadingProgress(context: Context) {
  const { sessionId, scrollRef, stickRef, rows, indices, settled, later, ready, unread } = context;
  const [dividerBefore, setDividerBefore] = useState<string>();
  const [visit] = useState(() => sessionId ? getReadingAnchor(sessionId) : undefined);
  const pending = useRef<ReadingAnchor | undefined>(visit);
  const request = useRef<AbortController>();
  const loadedHost = useRef<string>();
  const temporary = useRef(false);
  const manual = useRef(false);
  const current = useRef(context);
  const schedule = useRef<(restart?: boolean) => void>();
  const [restoreTick, retry] = useState(0);
  const tail = rows[indices[indices.length - 1]];

  const interrupt = useCallback((reason: "jump" | "latest" | "scroll") => {
    request.current?.abort();
    request.current = undefined;
    pending.current = undefined;
    temporary.current = reason === "jump";
    manual.current = reason === "scroll";
    loadedHost.current = undefined;
    if (reason !== "scroll") setDividerBefore(undefined);
    if (reason === "latest" && sessionId) {
      saveReadingAnchor(sessionId, { messageId: "", offset: 0, atBottom: true });
    }
    schedule.current?.();
  }, [sessionId]);

  useLayoutEffect(() => { current.current = context; });

  useLayoutEffect(() => {
    const state = current.current;
    const scroll = scrollRef.current;
    const anchor = pending.current;
    if (!sessionId || !anchor || !scroll?.clientHeight || !ready || !settled || request.current) return;
    if (anchor.atBottom && !foreground(scroll)) return;
    const point = anchor.atBottom ? anchor.lastSeen : anchor;
    if (!point?.messageId) { pending.current = undefined; return; }
    const index = loadedHost.current ? rows.findIndex(row => row.id === loadedHost.current) : readingIndex(rows, point);
    if (index < 0) {
      // A target response can precede the queued React commit. Wait for the
      // next snapshot instead of starting another request for the same page.
      if (loadedHost.current) return;
      const controller = new AbortController();
      request.current = controller;
      void state.loadHistory(sessionId, point.messageId, { signal: controller.signal }).then(host => {
        if (controller.signal.aborted) return;
        if (!host) {
          clearReadingAnchor(sessionId);
          pending.current = undefined;
        } else {
          // A history commit can arrive a frame after the page response.
          loadedHost.current = host.id;
        }
      }).catch(() => {
        if (!controller.signal.aborted) pending.current = undefined;
      }).finally(() => {
        if (controller.signal.aborted) return;
        request.current = undefined;
        retry(n => n + 1);
        schedule.current?.();
      });
      return;
    }
    const key = state.rowKeys[index];
    const row = elementFor(scroll, key);
    if (!row) {
      if (!state.reveal(key)) pending.current = undefined;
      return;
    }
    loadedHost.current = undefined;
    const viewport = scroll.getBoundingClientRect();
    if (!anchor.atBottom) {
      stickRef.current = false;
      scroll.scrollTop += bookmarkTop(row, point) - viewport.top;
      pending.current = undefined;
      return;
    }
    const next = indices[indices.indexOf(index) + 1];
    const within = continuationTop(row, point);
    const nextRow = next === undefined ? undefined : elementFor(scroll, state.rowKeys[next]);
    const boundary = within ?? nextRow?.getBoundingClientRect().top ?? row.getBoundingClientRect().bottom;
    const remaining = scroll.scrollHeight - scroll.scrollTop - (boundary - viewport.top);
    if (needsResume(remaining, scroll.clientHeight, later > 0)) {
      stickRef.current = false;
      scroll.scrollTop += boundary - viewport.top - 40;
      if (within == null && next !== undefined) setDividerBefore(state.rowKeys[next]);
      pending.current = undefined;
    } else {
      // Keep the original point until the cached tail has been revalidated.
      stickRef.current = true;
      scroll.scrollTop = scroll.scrollHeight;
    }
  }, [restoreTick, sessionId, ready, settled, rows, indices, scrollRef, stickRef, later]);

  useEffect(() => {
    const scroll = scrollRef.current;
    if (!sessionId || !scroll) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let frame = 0;
    const cancel = () => { clearTimeout(timer); timer = undefined; };
    const flush = () => persistReadingAnchor(sessionId);
    const confirm = () => {
      timer = undefined;
      const state = current.current;
      if (!foreground(scroll) || temporary.current || request.current || !state.ready || !state.settled) return;
      if (!state.canConfirm(sessionId)) { arm(); return; }
      if (state.later || scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop > 2) {
        flush();
        return;
      }
      const index = state.indices.at(-1);
      if (index === undefined) return;
      const message = state.rows[index];
      if (message.role === "assistant" && isReplyPlaceholder(message.blocks)) return;
      const row = elementFor(scroll, state.rowKeys[index]);
      const viewport = scroll.getBoundingClientRect();
      const rect = row?.getBoundingClientRect();
      if (!row || !rect?.height || rect.bottom <= viewport.top || rect.bottom > viewport.bottom + 2) return;
      pending.current = undefined;
      manual.current = false;
      stickRef.current = true;
      saveReadingAnchor(sessionId, {
        atBottom: true, messageId: "", offset: 0, lastSeen: seenEnd(row, state.rows[index]),
      });
      flush();
      setDividerBefore(undefined);
      if (state.unread) state.clearUnread(sessionId, true);
    };
    function arm(restart = true) {
      if (!restart && timer) return;
      cancel();
      if (!temporary.current && document.visibilityState === "visible" && document.hasFocus()) {
        timer = setTimeout(confirm, DWELL_MS);
      }
    }
    schedule.current = arm;
    const save = () => {
      frame = 0;
      if (!manual.current || temporary.current || !foreground(scroll)) return;
      const state = current.current;
      if (stickRef.current && !state.later) {
        // Reaching the end changes where the next visit starts immediately.
        // It still takes a full visible dwell to acknowledge the reply.
        const prior = getReadingAnchor(sessionId);
        if (prior?.messageId && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight <= 2) {
          saveReadingAnchor(sessionId, { messageId: "", offset: 0, atBottom: true, lastSeen: prior.lastSeen });
        }
        return;
      }
      const { top, bottom } = scroll.getBoundingClientRect();
      for (const row of scroll.querySelectorAll<HTMLElement>("[data-find-row]")) {
        const rect = row.getBoundingClientRect();
        if (rect.top >= bottom) break;
        if (!rect.height || rect.bottom <= top) continue;
        const source = state.rows[state.rowKeys.indexOf(row.dataset.findRow!)];
        if (source?.id) saveReadingAnchor(sessionId, {
          ...bookmark(row, source, top), atBottom: false, lastSeen: getReadingAnchor(sessionId)?.lastSeen,
        });
        break;
      }
    };
    const onScroll = () => {
      if (manual.current && !frame) frame = requestAnimationFrame(save);
      // Streaming may pin on every frame. A continuously visible tail still
      // makes progress even when the model never pauses for half a second.
      if (!stickRef.current || !timer) arm();
    };
    const visibility = () => {
      if (!foreground(scroll)) {
        cancel();
        if (!temporary.current && stickRef.current && !pending.current) {
          const saved = getReadingAnchor(sessionId);
          if (saved?.atBottom && saved.lastSeen) pending.current = saved;
        }
        flush();
        return;
      }
      if (pending.current) retry(n => n + 1);
      arm();
    };
    const resize = new ResizeObserver(visibility);
    resize.observe(scroll);
    scroll.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("blur", visibility);
    window.addEventListener("focus", visibility);
    window.addEventListener("pagehide", flush);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      cancel();
      cancelAnimationFrame(frame);
      request.current?.abort();
      request.current = undefined;
      schedule.current = undefined;
      resize.disconnect();
      scroll.removeEventListener("scroll", onScroll);
      window.removeEventListener("blur", visibility);
      window.removeEventListener("focus", visibility);
      window.removeEventListener("pagehide", flush);
      document.removeEventListener("visibilitychange", visibility);
      flush();
    };
  }, [scrollRef, sessionId, stickRef]);

  useEffect(() => { schedule.current?.(); }, [tail?.id, ready, settled, unread, later]);
  useEffect(() => { schedule.current?.(false); }, [tail]);
  return { interrupt, dividerBefore };
}
