"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ChatMsg } from "../streamCore";

const FOLLOW_AWAY_PX = 80;
const JUMP_AWAY_PX = 240;
const SCROLL_INTENT_MS = 350;

function measureScroll(el: HTMLDivElement) {
  return { el, top: el.scrollTop, height: el.scrollHeight, viewport: el.clientHeight };
}

export function useTranscriptViewport({ messages, sessionId, unread }: {
  unread: boolean;
  messages: readonly ChatMsg[];
  sessionId: string | null | undefined;
}) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const innerRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const resetTranscriptWindowRef = useRef<(() => void) | null>(null);
  const hasLaterRef = useRef(false);
  const lastScroll = useRef<ReturnType<typeof measureScroll>>();
  const scrollIntent = useRef<{ el: HTMLDivElement; forward: boolean; until: number }>();
  const [hasLater, setHasLater] = useState(false);
  const [showJumpLatest, setShowJumpLatest] = useState(false);
  const jumpThreshold = useRef(JUMP_AWAY_PX);
  jumpThreshold.current = unread ? 2 : JUMP_AWAY_PX;

  const onWindowEndChange = useCallback((later: boolean) => {
    if (hasLaterRef.current === later) return;
    hasLaterRef.current = later;
    setHasLater(later);
  }, []);

  const syncLayout = useCallback((el: HTMLDivElement) => {
    const position = measureScroll(el);
    const max = Math.max(0, position.height - position.viewport);
    if (stickRef.current && !hasLaterRef.current && position.top !== max) {
      el.scrollTop = max;
      position.top = el.scrollTop;
    }
    lastScroll.current = position;
    return max - position.top;
  }, []);

  // ResizeObserver reports later image/highlight reflows. Token bursts and
  // resize notifications share one read/write per frame, with no retry chain.
  const frame = useRef<number | null>(null);
  const cancelPin = useCallback(() => {
    if (frame.current !== null) cancelAnimationFrame(frame.current);
    frame.current = null;
  }, []);
  const pinToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el || frame.current !== null) return;
    frame.current = requestAnimationFrame(() => {
      frame.current = null;
      if (scrollRef.current !== el) return;
      const away = syncLayout(el);
      setShowJumpLatest(!stickRef.current && away >= jumpThreshold.current);
    });
  }, [syncLayout]);

  useLayoutEffect(() => {
    setShowJumpLatest(false);
    return () => {
      cancelPin();
      lastScroll.current = undefined;
      scrollIntent.current = undefined;
    };
  }, [sessionId, cancelPin]);

  function noteScrollInput(el: HTMLDivElement, forward: boolean) {
    if (!forward && el.scrollTop > 0) {
      stickRef.current = false;
      cancelPin();
    }
    scrollIntent.current = { el, forward, until: performance.now() + SCROLL_INTENT_MS };
  }

  function trackScrollPosition(el: HTMLDivElement) {
    const before = lastScroll.current?.el === el ? lastScroll.current : undefined;
    const now = measureScroll(el);
    const away = now.height - now.top - now.viewport;
    lastScroll.current = now;

    // Scroll notifications can be delivered after a later render has moved the
    // bottom. Only actual scrolling changes the reader's following preference.
    const movement = before ? now.top - before.top : 0;
    const sameSize = before?.height === now.height && before.viewport === now.viewport;
    const input = scrollIntent.current;
    const matchesInput = input?.el === el && input.until > performance.now() && input.forward === (movement > 0);
    if (hasLaterRef.current) stickRef.current = false;
    else if (movement < 0 && (sameSize || matchesInput)) stickRef.current = false;
    else if (movement > 0 && (sameSize || matchesInput)) stickRef.current = away < FOLLOW_AWAY_PX;
    else if (input?.el === el && input.forward && input.until > performance.now() && away <= 1) stickRef.current = true;
    setShowJumpLatest(!stickRef.current && away >= jumpThreshold.current);
  }

  function jumpToLatest() {
    scrollIntent.current = undefined;
    stickRef.current = true;
    setShowJumpLatest(false);
    resetTranscriptWindowRef.current?.();
    pinToBottom();
  }

  useEffect(() => {
    if (stickRef.current || unread) pinToBottom();
  }, [messages, sessionId, pinToBottom, unread]);

  useEffect(() => {
    const onResize = () => {
      if (stickRef.current) pinToBottom();
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [pinToBottom]);

  // Layout changes can occur after streaming ends. WKWebView also needs an
  // explicit clamp when the content shrinks.
  useEffect(() => {
    const el = scrollRef.current;
    const inner = innerRef.current;
    if (!el || !inner || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(pinToBottom);
    observer.observe(inner, { box: "border-box" });
    observer.observe(el);
    return () => observer.disconnect();
  }, [sessionId, pinToBottom]);

  return {
    scrollRef, innerRef, stickRef, resetTranscriptWindowRef, hasLater, showJumpLatest,
    onWindowEndChange, noteScrollInput, trackScrollPosition, pinToBottom, jumpToLatest,
  };
}
