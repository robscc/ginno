"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatMsg } from "../streamCore";

const FOLLOW_AWAY_PX = 80;
const JUMP_AWAY_PX = 240;

export function useTranscriptViewport({ messages, sessionId }: {
  messages: readonly ChatMsg[];
  sessionId: string | null | undefined;
}) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const innerRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const resetTranscriptWindowRef = useRef<(() => void) | null>(null);
  const hasLaterRef = useRef(false);
  const [hasLater, setHasLater] = useState(false);
  const [showJumpLatest, setShowJumpLatest] = useState(false);

  const onWindowEndChange = useCallback((later: boolean) => {
    if (hasLaterRef.current === later) return;
    hasLaterRef.current = later;
    setHasLater(later);
  }, []);

  // Keep pinning while Markdown and images lay out across frames. Leaving the
  // bottom or reaching the end of an older history window stops the loop.
  const pinToBottom = useCallback((frames = 12) => {
    let left = frames;
    const attempt = () => {
      const el = scrollRef.current;
      if (!el || !stickRef.current || hasLaterRef.current) return;
      el.scrollTop = el.scrollHeight;
      if (--left > 0) requestAnimationFrame(attempt);
    };
    requestAnimationFrame(attempt);
  }, []);

  function trackScrollPosition(el: HTMLDivElement) {
    const away = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickRef.current = !hasLaterRef.current && away < FOLLOW_AWAY_PX;
    setShowJumpLatest(away >= JUMP_AWAY_PX);
  }

  function jumpToLatest() {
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
      const max = Math.max(0, el.scrollHeight - el.clientHeight);
      if (stickRef.current && !hasLaterRef.current && el.scrollTop !== max) el.scrollTop = max;
      setShowJumpLatest(max - el.scrollTop >= JUMP_AWAY_PX);
    });
    observer.observe(inner);
    observer.observe(el);
    return () => observer.disconnect();
  }, [sessionId]);

  return {
    scrollRef, innerRef, stickRef, resetTranscriptWindowRef, hasLater, showJumpLatest,
    onWindowEndChange, trackScrollPosition, pinToBottom, jumpToLatest,
  };
}
