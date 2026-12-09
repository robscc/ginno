"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatMsg } from "../streamCore";

const FOLLOW_AWAY_PX = 80;
const JUMP_AWAY_PX = 240;
const SCROLL_INTENT_MS = 350;

function measureScroll(el: HTMLDivElement) {
  return { el, top: el.scrollTop, height: el.scrollHeight, viewport: el.clientHeight };
}

export function useTranscriptViewport({ messages, sessionId }: {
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

  // Keep pinning while Markdown and images lay out across frames. Leaving the
  // bottom or reaching the end of an older history window stops the loop.
  const pinToBottom = useCallback((frames = 12) => {
    let left = frames;
    const attempt = () => {
      const el = scrollRef.current;
      if (!el || !stickRef.current || hasLaterRef.current) return;
      syncLayout(el);
      if (--left > 0) requestAnimationFrame(attempt);
    };
    requestAnimationFrame(attempt);
  }, [syncLayout]);

  function noteScrollInput(el: HTMLDivElement, forward: boolean) {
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
    else if (movement && (sameSize || matchesInput)) stickRef.current = away < FOLLOW_AWAY_PX;
    setShowJumpLatest(!stickRef.current && away >= JUMP_AWAY_PX);
  }

  function jumpToLatest() {
    scrollIntent.current = undefined;
    stickRef.current = true;
    setShowJumpLatest(false);
    resetTranscriptWindowRef.current?.();
    pinToBottom();
  }

  useEffect(() => {
    if (stickRef.current) pinToBottom();
  }, [messages, pinToBottom]);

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
    const observer = new ResizeObserver(() => {
      const away = syncLayout(el);
      setShowJumpLatest(!stickRef.current && away >= JUMP_AWAY_PX);
    });
    observer.observe(inner);
    observer.observe(el);
    return () => {
      observer.disconnect();
      lastScroll.current = undefined;
      scrollIntent.current = undefined;
    };
  }, [sessionId, syncLayout]);

  return {
    scrollRef, innerRef, stickRef, resetTranscriptWindowRef, hasLater, showJumpLatest,
    onWindowEndChange, noteScrollInput, trackScrollPosition, pinToBottom, jumpToLatest,
  };
}
