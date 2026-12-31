"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { HistoryReadOptions } from "../engine/history";
import type { HistoryTarget } from "@/lib/api/sessions";
import type { MutableRefObject, RefObject } from "react";
import { flashMessageAnchor } from "@/components/shell/searchShared";
import { focusActiveHit } from "./findHighlight";
import { FIND_REVEAL_ROW } from "@/lib/sessionFind";
import {
  SLICE_INITIAL_BLOCKS, SLICE_MAX_MSGS, SLICE_STEP_BLOCKS, clampSkip, sliceResetNeeded, sliceStart,
} from "@/lib/transcriptSlices";
import type { foldReportRows } from "../blocks/reportFold";
import type { ChatMsg } from "../streamCore";
import { readingMessageId, readingRowKey, visibleSourceIndices } from "./transcriptReading";
import { pushNotice } from "@/lib/notice";
import { useChatT } from "@/components/chat/blocks/i18n";
import { clearReadingAnchor, getReadingAnchor, saveReadingAnchor } from "@/lib/sessionReading";

const WINDOW_ROWS = 80;
const WINDOW_STEP = 60;
const TARGET_CONTEXT = 8;

interface ReadingWindow {
  sessionId: string | undefined;
  firstKey: string;
  start: number;
  target: number;
}

interface MessageJump {
  id: string;
  controller: AbortController;
  until: number;
  block: number | null;
}

function rowElement(scroll: HTMLElement, key: string) {
  return scroll.querySelector<HTMLElement>(`[data-find-row="${CSS.escape(key)}"]`);
}

function firstVisibleRow(scroll: HTMLElement) {
  const { top, bottom } = scroll.getBoundingClientRect();
  for (const row of scroll.querySelectorAll<HTMLElement>("[data-find-row]")) {
    const rect = row.getBoundingClientRect();
    if (rect.top >= bottom) break;
    if (rect.bottom > top && rect.height > 0) return { row, top: rect.top };
  }
}

export function useTranscriptWindow({
  sessionId, messages, folded, rowKeys, scrollRef, stickRef, resetTranscriptWindowRef,
  transcriptScrollInputRef, onWindowEndChange, loadHistory,
}: {
  sessionId: string | undefined;
  messages: ChatMsg[];
  folded: ReturnType<typeof foldReportRows<ChatMsg>>;
  rowKeys: string[];
  scrollRef: RefObject<HTMLDivElement | null>;
  stickRef: MutableRefObject<boolean>;
  resetTranscriptWindowRef: MutableRefObject<(() => void) | null>;
  transcriptScrollInputRef: MutableRefObject<((forward?: boolean, home?: boolean) => void) | null>;
  onWindowEndChange: (hasLater: boolean) => void;
  loadHistory: (sid: string, target: string, options?: HistoryReadOptions) => Promise<HistoryTarget | null>;
}) {
  // 回源回落提示的文案（chat.remember.sourceMissing）；hook 内取，与消息操作条同一 catalog
  const { tr } = useChatT();
  const trRef = useRef(tr);      // 供 layoutEffect 里的回源回落提示取文案（不进依赖数组）
  trRef.current = tr;
  // Absorbed reports use their host row, and obsolete failure banners are hidden.
  const indices = useMemo(() => visibleSourceIndices(messages, folded), [folded, messages]);
  const [reading, setReading] = useState<ReadingWindow | null>(null);
  const view = reading?.sessionId === sessionId ? reading : null;
  const keyAt = (index: number) => rowKeys[indices[index]];
  const tailStart = Math.max(0, indices.length - WINDOW_ROWS);
  const savedStart = view ? indices.findIndex((index) => rowKeys[index] === view.firstKey) : -1;
  const start = view ? Math.min(savedStart < 0 ? view.start : savedStart, tailStart) : tailStart;
  const end = Math.min(start + WINDOW_ROWS, indices.length);
  const size = end - start;
  const later = indices.length - end;
  const counts = indices.slice(start, end).map((index) => folded.rows[index].blocks.length);
  const countsRef = useRef(counts);
  countsRef.current = counts;

  // Start tail visits at the end. For jumps, mount the target and its immediate
  // context first, then fill both sides with the same block and row budgets.
  const [slice, setSlice] = useState({ sid: sessionId, view, from: 0, to: WINDOW_ROWS });
  const previousLength = useRef(0);
  const committed = useRef<{ sid: string | undefined; firstKey: string; view: ReadingWindow | null; atEnd: boolean; length: number }>();
  const previous = committed.current;
  // The tail normally follows new rows. If the reader has scrolled back and
  // an append would discard recent history, keep the same rows in place.
  let preservedSlice = false;
  if (!view && !stickRef.current && previous && previous.sid === sessionId && previous.length < indices.length) {
    const priorStart = indices.findIndex((index) => rowKeys[index] === previous.firstKey);
    if (priorStart >= 0 && priorStart < start) {
      const held = { sessionId, firstKey: previous.firstKey, start: priorStart, target: 0 };
      setReading(held);
      setSlice({ ...slice, view: held });
      preservedSlice = true;
    }
  } else if (view && later && stickRef.current && previous?.view === view && previous.atEnd) {
    // Resume following only from the displayed window. A final scroll event
    // from the tail can arrive before a newly requested history window commits.
    setReading(null);
  }
  const freshTail = !view && sliceResetNeeded(
    { sid: slice.sid, len: previousLength.current }, sessionId, indices.length,
  );
  if (!preservedSlice && (slice.view !== view || slice.sid !== sessionId || freshTail)) {
    const target = view?.target;
    const initialEnd = target === undefined ? size : Math.min(size, target + TARGET_CONTEXT + 1);
    const initialStart = sliceStart(counts, initialEnd, SLICE_INITIAL_BLOCKS);
    setSlice({ sid: sessionId, view, from: target === undefined ? initialStart : Math.min(target, initialStart),
      to: view ? initialEnd : WINDOW_ROWS });
  }
  previousLength.current = indices.length;
  const to = Math.min(size, slice.to);
  const from = clampSkip(slice.from, to);
  const rendered = indices.slice(start + from, start + to);
  const prependAnchor = useRef<{ key: string; top: number } | null>(null);
  const forwardIntentUntil = useRef(0);
  const position = useRef<{ key: string; edge: ScrollLogicalPosition; focus: boolean; top?: number } | null>(null);
  const pendingMessage = useRef<MessageJump | null>(null);
  const fillTailBeforePaint = useRef(false);
  const [, setRestoreTick] = useState(0);
  const restoring = useRef<AbortController | null>(null);
  const restoreDataRef = useRef({ messages, rowKeys });
  restoreDataRef.current = { messages, rowKeys };

  // The list is keyed by session. The new visit starts with the tail window.
  useLayoutEffect(() => {
    stickRef.current = true;
  }, [sessionId, stickRef]);

  useLayoutEffect(() => {
    committed.current = { sid: sessionId, firstKey: keyAt(start), view, atEnd: later === 0, length: indices.length };
    onWindowEndChange(later > 0);
    const scroll = scrollRef.current;
    if (!scroll) return;
    if (position.current) {
      const { key, edge, focus, top } = position.current;
      position.current = null;
      const row = rowElement(scroll, key);
      if (row && top !== undefined) scroll.scrollTop += row.getBoundingClientRect().top - top;
      else row?.scrollIntoView({ block: edge });
      if (focus) row?.focus({ preventScroll: true });
    } else if (prependAnchor.current) {
      // Use the retained row's measured position. Chromium may already have
      // compensated via native scroll anchoring, so only apply any remainder.
      const { key, top } = prependAnchor.current;
      const row = rowElement(scroll, key);
      if (row) scroll.scrollTop += row.getBoundingClientRect().top - top;
    }
    prependAnchor.current = null;
  });

  useLayoutEffect(() => {
    const scroll = scrollRef.current;
    if (scroll && !view && fillTailBeforePaint.current && from > 0 &&
        scroll.clientHeight > 0 && scroll.scrollHeight <= scroll.clientHeight) {
      // If the first slice cannot scroll, later prepends would visibly move
      // the last message down. Fill this viewport before the browser paints.
      setSlice((current) => ({ ...current, from: Math.max(0, from - SLICE_MAX_MSGS) }));
      return;
    }
    fillTailBeforePaint.current = false;
    if (scroll && !later && stickRef.current) scroll.scrollTop = scroll.scrollHeight;
  }, [start, from, to, later, view, sessionId, scrollRef, stickRef]);

  useEffect(() => {
    if (from === 0 && to === size) return;
    const id = setTimeout(() => {
      const scroll = scrollRef.current;
      if (from && scroll && !stickRef.current && scroll.scrollTop > 0) {
        const visible = firstVisibleRow(scroll);
        const key = visible?.row.dataset.findRow;
        if (visible && key) prependAnchor.current = { key, top: visible.top };
      }
      setSlice((current) => {
        const counts = countsRef.current;
        if (from) return { ...current, from: sliceStart(counts, from, SLICE_STEP_BLOCKS) };
        const remaining = counts.slice(to).reverse();
        return { ...current, to: counts.length - sliceStart(remaining, remaining.length, SLICE_STEP_BLOCKS) };
      });
    }, 16);
    return () => clearTimeout(id);
  }, [from, to, size, view, sessionId, scrollRef, stickRef]);

  useEffect(() => {
    if (from === 0 && to === size) window.dispatchEvent(new Event("ginno:transcript-slices-settled"));
  }, [from, to, size, view, sessionId]);

  const open = (nextStart: number, target: number) => {
    forwardIntentUntil.current = 0;
    prependAnchor.current = null;
    stickRef.current = false;
    setReading({ sessionId, firstKey: keyAt(nextStart), start: nextStart, target: target - nextStart });
  };

  const move = (direction: -1 | 1, focus: boolean, preserveOffset = false) => {
    const nextStart = Math.max(0, Math.min(tailStart, start + direction * WINDOW_STEP));
    const overlap = direction < 0 ? start : Math.max(start, end - 1);
    const key = keyAt(overlap);
    const scroll = scrollRef.current;
    const top = preserveOffset && scroll ? rowElement(scroll, key)?.getBoundingClientRect().top : undefined;
    position.current = { key, edge: direction < 0 ? "end" : "start", focus, top };
    cancelMessageJump();
    open(nextStart, overlap);
  };

  const reveal = (key: string) => {
    forwardIntentUntil.current = 0;
    const target = indices.findIndex((index) => rowKeys[index] === key);
    if (target < 0) return false;
    stickRef.current = false;
    if (target >= start + from && target < start + to) return true;
    const nextStart = target >= start && target < end ? start :
      Math.max(0, Math.min(tailStart, target - Math.floor(WINDOW_ROWS / 2)));
    open(nextStart, target);
    return true;
  };

  const pendingPage = useRef<{ sid: typeof sessionId; key: string; length: number; focus: boolean }>();
  const moveAfterLoad = (focus: boolean) => {
    cancelMessageJump();
    const intent = { sid: sessionId, key: keyAt(start), length: indices.length, focus };
    stickRef.current = false;
    pendingPage.current = intent;
    return () => { if (pendingPage.current === intent) pendingPage.current = undefined; };
  };
  useLayoutEffect(() => {
    const page = pendingPage.current;
    if (!page || page.sid !== sessionId || indices.length === page.length) return;
    pendingPage.current = undefined;
    const overlap = indices.findIndex((index) => rowKeys[index] === page.key);
    if (overlap < 0) return;
    position.current = { key: page.key, edge: "end", focus: page.focus };
    open(Math.max(0, Math.min(tailStart, overlap - WINDOW_STEP)), overlap);
  });

  const messageRow = (id: string) => {
    const source = messages.findIndex((message) => message.id === id);
    const host = folded.absorbed.has(source) ? folded.origins.findIndex((origins) =>
      origins.some((origin) => origin.row === source),
    ) : source;
    return { source, host, key: rowKeys[host] };
  };

  const handlePendingMessage = () => {
    const target = pendingMessage.current;
    if (!target) return;
    if (Date.now() >= target.until) {
      cancelMessageJump();
      return;
    }
    const scroll = scrollRef.current;
    const { source, host, key } = messageRow(target.id);
    if (!scroll || !key) return;
    const row = rowElement(scroll, key);
    if (!row) {
      reveal(key);
      return;
    }
    cancelMessageJump();
    stickRef.current = false;
    row.scrollIntoView({ block: "center" });
    flashMessageAnchor(row);
    if (target.block != null) {
      const blockIdx = folded.origins[host].findIndex((origin) => origin.row === source && origin.block === target.block);
      if (blockIdx >= 0) cancelToolReveal.current = focusActiveHit(scroll, { rowKey: key, blockIdx, occurrence: 0 }, "", () => {});
    }
  };
  const cancelToolReveal = useRef<() => void>();
  function cancelMessageJump() {
    const request = pendingMessage.current;
    pendingMessage.current = null;
    request?.controller.abort();
  }

  const latest = () => {
    stickRef.current = true;
    if (sessionId) saveReadingAnchor(sessionId, { messageId: "", offset: 0, atBottom: true });
    temporaryJump.current = false;
    restoring.current?.abort();
    forwardIntentUntil.current = 0;
    cancelMessageJump();
    pendingPage.current = undefined;
    position.current = null;
    prependAnchor.current = null;
    cancelToolReveal.current?.();
    fillTailBeforePaint.current = view !== null;
    setReading(null);
  };

  const advanceAtBottom = () => {
    const scroll = scrollRef.current;
    if (!later || !scroll || pendingMessage.current || position.current || to !== size ||
        forwardIntentUntil.current <= performance.now() ||
        scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight > 48) return;
    move(1, false, true);
  };

  const actions = useRef({ reveal, handlePendingMessage, latest, advanceAtBottom });
  actions.current = { reveal, handlePendingMessage, latest, advanceAtBottom };

  useLayoutEffect(() => {
    handlePendingMessage();
  });

  // ─── 07B reading anchor save / restore (cold session switch) ─────────────
  // A programmatic jump is temporary until the reader scrolls manually.
  const temporaryJump = useRef(false);
  const saveAnchorRef = useRef<() => void>(() => {});
  saveAnchorRef.current = () => {
    const scroll = scrollRef.current;
    if (!scroll || !sessionId || restoring.current || temporaryJump.current) return;
    // Follow intent survives reflow before the next ResizeObserver frame.
    if (stickRef.current && !later) {
      saveReadingAnchor(sessionId, { messageId: "", offset: 0, atBottom: true });
      return;
    }
    const visible = firstVisibleRow(scroll);
    const key = visible?.row.dataset.findRow;
    if (!visible || !key) return;
    const id = readingMessageId(messages, rowKeys, key);
    if (!id) return;
    saveReadingAnchor(sessionId, {
      messageId: id,
      offset: visible.top - scroll.getBoundingClientRect().top,
      atBottom: false,
    });
  };
  useEffect(() => {
    const scroll = scrollRef.current;
    if (!scroll || !sessionId) return;
    let raf = 0;
    const onScroll = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => { raf = 0; saveAnchorRef.current(); });
    };
    scroll.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      if (raf) cancelAnimationFrame(raf);
      scroll.removeEventListener("scroll", onScroll);
    };
  }, [sessionId, scrollRef]);

  // Restore only once per visit, after the tail window has mounted. A missing
  // anchor (compacted/deleted) falls back to the latest messages silently.
  useEffect(() => {
    if (!sessionId) return;
    const anchor = getReadingAnchor(sessionId);
    if (!anchor || anchor.atBottom || !anchor.messageId) return;
    const controller = new AbortController();
    restoring.current = controller;
    const finish = () => {
      if (restoring.current === controller) restoring.current = null;
    };
    controller.signal.addEventListener("abort", finish, { once: true });
    const apply = (id: string): boolean => {
      if (controller.signal.aborted) return false;
      const latest = restoreDataRef.current;
      const key = readingRowKey(latest.messages, latest.rowKeys, id);
      const scroll = scrollRef.current;
      if (!key || !scroll) return false;
      if (!actions.current.reveal(key)) return false;
      stickRef.current = false;
      position.current = {
        key, edge: "start", focus: false,
        top: scroll.getBoundingClientRect().top + anchor.offset,
      };
      finish();
      setRestoreTick((n) => n + 1);
      return true;
    };
    const run = async () => {
      if (apply(anchor.messageId)) return;
      let host = null;
      try {
        host = await loadHistory(sessionId, anchor.messageId, { signal: controller.signal });
      } catch { finish(); return; }
      if (controller.signal.aborted) return;
      if (!host) {
        // Compaction / deletion removed the anchor: resume at latest and drop
        // the stale anchor so every later visit does not refetch it.
        clearReadingAnchor(sessionId);
        actions.current.latest();
        return;
      }
      // A queued display commit may take longer than two animation frames.
      const id = host.id;
      const until = performance.now() + 3000;
      const restore = () => {
        if (controller.signal.aborted || apply(id)) return;
        if (performance.now() < until) requestAnimationFrame(restore);
        else finish();
      };
      restore();
    };
    void run();
    return () => controller.abort();
    // One-shot per session visit; later message appends must not re-run it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, loadHistory]);

  useLayoutEffect(() => {
    resetTranscriptWindowRef.current = () => actions.current.latest();
    return () => { resetTranscriptWindowRef.current = null; };
  }, [resetTranscriptWindowRef]);

  useLayoutEffect(() => {
    transcriptScrollInputRef.current = (forward, home) => {
      // Home targets the top of this window, even while earlier slices are mounting.
      if (home) {
        stickRef.current = false;
        prependAnchor.current = null;
        position.current = null;
        cancelMessageJump();
        setSlice(current => current.from ? { ...current, from: 0 } : current);
      }
      if (forward !== undefined) {
        temporaryJump.current = false;
        restoring.current?.abort();
      }
      // Require user input before advancing. Programmatic reveal and pinning also scroll.
      if (forward !== undefined) forwardIntentUntil.current = forward ? performance.now() + 350 : 0;
      actions.current.advanceAtBottom();
    };
    return () => { transcriptScrollInputRef.current = null; };
  }, [transcriptScrollInputRef, stickRef]);

  useLayoutEffect(() => {
    const jump = (id: string) => {
      if (!sessionId) return;
      temporaryJump.current = true;
      restoring.current?.abort();
      cancelMessageJump();
      cancelToolReveal.current?.();
      const controller = new AbortController();
      const request: MessageJump = { id, controller, block: null, until: Infinity };
      pendingMessage.current = request;
      void loadHistory(sessionId, id, { signal: controller.signal }).then((host) => {
        if (pendingMessage.current !== request) return;
        if (!host) {
          // 回源目标不在历史里（已压缩/已删）：按契约 §6 回落到最新，而不是停在原地。
          // 回落必须**明说**：不提示的话用户会把「高亮的最新消息」误当成记忆的原始来源。
          pendingMessage.current = null;
          window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: sessionId }));
          pushNotice("warn", trRef.current("remember.sourceMissing"), { source: "general", inbox: false, dedupeKey: `remember:source-missing:${sessionId}` });
          return;
        }
        request.id = host.id;
        request.block = host.block;
        request.until = Date.now() + 3000;
        actions.current.handlePendingMessage();
      }).catch(() => { if (pendingMessage.current === request) pendingMessage.current = null; });
      actions.current.handlePendingMessage();
    };
    const onMessage = (event: Event) => {
      const id = (event as CustomEvent<string>).detail;
      if (id) jump(id);
    };
    const onFind = (event: Event) => {
      const { rowKey, scrollEl } = (event as CustomEvent<{ rowKey: string; scrollEl: HTMLElement }>).detail;
      if (scrollEl !== scrollRef.current) return;
      temporaryJump.current = true;
      restoring.current?.abort();
      cancelMessageJump();
      cancelToolReveal.current?.();
      actions.current.reveal(rowKey);
    };
    window.addEventListener("ginno:scroll-to-message", onMessage);
    window.addEventListener(FIND_REVEAL_ROW, onFind);
    return () => {
      cancelMessageJump();
      cancelToolReveal.current?.();
      window.removeEventListener("ginno:scroll-to-message", onMessage);
      window.removeEventListener(FIND_REVEAL_ROW, onFind);
    };
  }, [sessionId, scrollRef, loadHistory]);

  return { rendered, earlier: start, later, move, moveAfterLoad };
}
