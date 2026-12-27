"use client";

// useShellShortcuts — 全局键盘快捷键（自 AppShell.tsx 机械拆出，行为逐字
// 一致）：⌘N 回首页（新会话延迟到首发才建）、⌘K 会话搜索、⌘F 会话内搜索
// 转发，以及 Backspace 不触发页面后退。

import { useEffect } from "react";

export function useShellShortcuts({
  setActiveSessionForNav,
  router,
  searchOpen,
  setSearchOpen,
}: {
  setActiveSessionForNav: (sid: string | null) => void;
  router: { push: (href: string) => void };
  searchOpen: boolean;
  setSearchOpen: (open: boolean) => void;
}) {
  // ⌘N → home (new session is created lazily on first send); ⌘K → session
  // search. Global on purpose: reachable from settings/kb/workflows too.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // The /pin window mounts AppShell only for its hooks — navigation
      // shortcuts must not hijack it (⌘↵/Esc belong to PinApp there).
      if (window.location.pathname === "/pin") return;
      if (!(e.metaKey || e.ctrlKey) || e.shiftKey || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === "n") {
        e.preventDefault();
        setActiveSessionForNav(null);
        if (window.location.pathname !== "/") router.push("/");
      } else if (k === "k") {
        e.preventDefault();
        setSearchOpen(true);
      } else if (k === "f") {
        // ⌘F 会话内搜索（session-find-bar-design §6.1）：经 window 事件转发
        // 给 ChatStream 的 useSessionFind；⌘K modal 打开时不响应（门控）。
        if (searchOpen) return;
        e.preventDefault(); // 接管：WKWebView 无原生 find；兜住 dev Chrome 原生 Ctrl+F
        window.dispatchEvent(new CustomEvent("ginno:find-open"));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [setActiveSessionForNav, router, searchOpen]);

  // Backspace 不触发页面后退（2026-10-11 用户反馈）。macOS WKWebView 的
  // 默认行为：非可编辑焦点处按 Backspace = history.back()，在 Tauri 壳里
  // 会把用户「弹」回上一个路由。输入框/文本域/contentEditable（含
  // CodeMirror 类编辑器）里的退格是删字符，必须放行；带修饰键的组合
  // （Cmd/Ctrl/Alt+Backspace）不是后退路径，也不拦。
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Backspace" || e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}
