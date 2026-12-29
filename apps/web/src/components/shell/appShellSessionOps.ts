"use client";

// appShellSessionOps — AppShell 的会话打开/Fork/待打开投递（自 AppShell.tsx
// 机械拆出，行为逐字一致）。

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import { runReplayable } from "@/components/scheduled/shared";
import type { useGinno } from "@/lib/store";
import type { SessionMeta } from "@/lib/types";

type ShellTc = ReturnType<typeof useTranslations<"shell">>;
type PushRouter = { push: (href: string) => void };

export function createOpenRaceSession({
  g,
  router,
  openSession,
}: {
  g: ReturnType<typeof useGinno>;
  router: PushRouter;
  openSession: (sid: string, messageId?: string, resumeReading?: boolean) => void;
}) {
  return async (source: SessionMeta, signal: AbortSignal) => {
    if (source.type !== "scheduled") {
      openSession(source.id);
      return;
    }
    if (source.schedule_run_id) {
      try {
        const run = await api.getScheduleRun(source.schedule_run_id, signal);
        if (signal.aborted) return;
        if (run.session_id === source.id && runReplayable(run)) {
          void api.markScheduleRunsSeen({ run_id: run.run_id }).catch(() => {});
          g.openScheduleRun(run);
          return;
        }
      } catch (error) {
        if (signal.aborted) return;
        if ((error as { ginnoStatus?: number }).ginnoStatus !== 404) throw error;
      }
    }
    router.push("/scheduled");
  };
}

export function createForkAndOpen({
  reloadSessions,
  openSession,
  t,
}: {
  reloadSessions: () => Promise<unknown> | void;
  openSession: (sid: string, messageId?: string, resumeReading?: boolean) => void;
  t: ShellTc;
}) {
  /** Fork 扇叶动作：复制会话 → 刷新侧栏 → 直接打开新会话。busy（turn 在
   * 跑）等拒绝只提示，不打断当前视图。 */
  return async (id: string) => {
    try {
      const r = await api.forkSession(id);
      if (r?.ok && r.new_id) {
        await reloadSessions();
        openSession(r.new_id);
        // P03-04：源会话回合进行中时副本只含完整回合——提示里注明，避免用户
        // 以为进行中的那轮也复制过来了。
        if (r.partial) pushNotice("info", t("session.forkedPartial"));
      } else if (r?.error === "busy") {
        pushNotice("error", t("session.forkBusy"));
      } else {
        pushNotice("error", t("session.forkFailed"));
      }
    } catch {
      pushNotice("error", t("session.forkFailed"));
    }
  };
}

export function usePendingOpen({
  pendingOpen,
  setPendingOpen,
  visibleSessionId,
  activeSessionId,
  ready,
  session,
  onWorkspace,
  reloadSessions,
  setActiveSessionForNav,
}: {
  pendingOpen: { sid: string; messageId?: string; resumeReading: boolean; waiting?: boolean } | null;
  setPendingOpen: (v: { sid: string; messageId?: string; resumeReading: boolean; waiting?: boolean } | null) => void;
  visibleSessionId: string | undefined;
  activeSessionId: string | null;
  ready: boolean;
  session: SessionMeta | null;
  onWorkspace: boolean;
  reloadSessions: () => Promise<unknown> | void;
  setActiveSessionForNav: (sid: string | null) => void;
}) {
  const tc = useTranslations("chat");
  const [waitingTarget, setWaitingTarget] = useState<{ sid: string } | null>(null);
  useEffect(() => {
    if (!waitingTarget) return;
    if (waitingTarget.sid !== visibleSessionId) {
      setWaitingTarget(null);
      return;
    }
    // History and the socket handshake can arrive in either order. Wait for
    // the decision surface, never put focus on an approval or skip button.
    const chat = document.querySelector<HTMLElement>(`[data-chat-session="${CSS.escape(waitingTarget.sid)}"]`);
    if (!chat) { setWaitingTarget(null); return; }
    const cancel = () => setWaitingTarget(current => current === waitingTarget ? null : current);
    const reveal = () => {
      const target = chat.querySelector<HTMLElement>('[data-waiting-turn]');
      if (!target?.getClientRects().length) return;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "nearest" });
      cancel();
    };
    const observer = new MutationObserver(reveal);
    observer.observe(chat, { childList: true, subtree: true });
    const expiry = window.setTimeout(cancel, 5000);
    window.addEventListener("pointerdown", cancel, true);
    window.addEventListener("keydown", cancel, true);
    reveal();
    return () => {
      observer.disconnect();
      clearTimeout(expiry);
      window.removeEventListener("pointerdown", cancel, true);
      window.removeEventListener("keydown", cancel, true);
    };
  }, [waitingTarget, visibleSessionId]);
  // The chat stays mounted off-route. Deliver a pick once its own transcript
  // is visible and its listeners have committed, including same-session picks.
  useEffect(() => {
    if (!pendingOpen) return;
    setWaitingTarget(null);
    if (pendingOpen.sid === activeSessionId) {
      if (visibleSessionId !== pendingOpen.sid) {
        if (!ready || session || !onWorkspace) return;
        let current = true;
        void api.getSession(pendingOpen.sid).then(() => {
          if (current) void reloadSessions();
        }).catch((error: unknown) => {
          if (!current || !(error instanceof Error) || !("ginnoStatus" in error) || error.ginnoStatus !== 404) return;
          pushNotice("warn", tc("sendFailed.sessionMissing"), { inbox: false });
          setActiveSessionForNav(null);
          setPendingOpen(null);
        });
        return () => { current = false; };
      }
      if (pendingOpen.waiting) setWaitingTarget({ sid: pendingOpen.sid });
      if (pendingOpen.messageId) {
        window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", { detail: pendingOpen.messageId }));
      } else if (!pendingOpen.resumeReading) {
        window.dispatchEvent(new CustomEvent("ginno:focus-latest", { detail: pendingOpen.sid }));
      }
    }
    setPendingOpen(null);
  }, [pendingOpen, visibleSessionId, activeSessionId, ready, session, onWorkspace, reloadSessions, setActiveSessionForNav, tc]);
}
