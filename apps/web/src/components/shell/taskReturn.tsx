import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft } from "lucide-react";
import { bookmarkTop } from "@/components/chat/stream/readingProgress";
import { getReadingAnchor, saveReadingAnchor, type ReadingAnchor } from "@/lib/sessionReading";
import { getSession, searchSessions } from "@/lib/api/sessions";
import { pushNotice } from "@/lib/notice";
import type { useGinno } from "@/lib/store";

export type TaskOrigin = {
  source: string;
  project: string;
  agentFilter: string | null;
  sessionsPane: boolean;
  title: string;
  target: string;
  tab: ReturnType<typeof useGinno>["rightTab"];
  open: boolean;
  details: boolean;
  expanded: boolean;
  collapsed: boolean;
  filter: string;
  trigger: HTMLElement | null;
  focusTab?: boolean;
  anchor?: Omit<ReadingAnchor, "updatedAt">;
  previous?: TaskOrigin;
};

function transcript(id: string) {
  return document.querySelector<HTMLElement>(`[data-chat-session="${CSS.escape(id)}"] [data-chat-scroll]`);
}

// The transcript may already be hidden behind single-pane details. Its last
// saved reading anchor remains valid even though all DOM rectangles are zero.
export function captureReading(id: string) {
  const scroll = transcript(id);
  if (scroll?.clientHeight) {
    const { top, bottom } = scroll.getBoundingClientRect();
    for (const row of scroll.querySelectorAll<HTMLElement>("[data-find-row][data-msg-id]")) {
      const rect = row.getBoundingClientRect();
      if (rect.height && rect.bottom > top && rect.top < bottom) {
        return { messageId: row.dataset.msgId!, offset: rect.top - top };
      }
    }
  }
  return getReadingAnchor(id);
}

export function useTaskReturn(active: string | null) {
  const [origin, setOrigin] = useState<TaskOrigin>();
  const [restoring, setRestoring] = useState<TaskOrigin>();
  useEffect(() => {
    if (origin && origin.target !== active) setOrigin(undefined);
  }, [origin, active]);

  useEffect(() => {
    if (!restoring) return;
    const { source, target, trigger, anchor, tab } = restoring;
    if (active !== source) { setRestoring(undefined); return; }
    const focusOrigin = () => {
      const id = CSS.escape(target);
      const fallback = document.querySelector<HTMLElement>(
        `[data-task-child="${id}"], [data-handle-id="${id}"][data-phase="waiting"] button[title]`,
      );
      const candidates = [
        ...(restoring.focusTab ? [] : [trigger, fallback]),
        document.getElementById(`right-panel-tab-${tab}`),
        document.querySelector<HTMLElement>('[data-chat-composer] textarea'),
      ];
      const control = candidates.find(el => el?.getClientRects().length);
      control?.focus({ preventScroll: true });
      if (!control?.closest("[data-chat-scroll]")) control?.scrollIntoView({ block: "nearest" });
    };
    // A hidden transcript cannot apply its viewport offset on mount. Correct
    // it once when details gives way to chat, leaving history loading to chat.
    const scroll = transcript(source);
    const align = () => {
      if (!scroll?.clientHeight) return;
      if (anchor?.messageId && !anchor.atBottom) {
        const row = scroll.querySelector<HTMLElement>(`[data-msg-id="${CSS.escape(anchor.messageId)}"]`);
        if (row) scroll.scrollTop += bookmarkTop(row, anchor) - scroll.getBoundingClientRect().top;
      }
      setRestoring(undefined);
    };
    const observer = new ResizeObserver(align);
    const frame = requestAnimationFrame(() => {
      focusOrigin();
      if (!scroll) setRestoring(undefined);
      else if (scroll.clientHeight) align();
      else observer.observe(scroll);
    });
    return () => { cancelAnimationFrame(frame); observer.disconnect(); };
  }, [restoring, active]);

  return {
    origin: origin?.target === active ? origin : undefined,
    remember: setOrigin,
    restore: (entry: TaskOrigin) => {
      if (entry.anchor) saveReadingAnchor(entry.source, entry.anchor);
      setOrigin(entry.previous);
      // Hidden running panels can still contain the stale button for a
      // completed turn until they resubscribe. Never focus that old action.
      const fromTurn = entry.trigger?.closest("[data-handle-id]");
      const pending = document.querySelector(`[data-chat-session="${CSS.escape(entry.target)}"] [data-waiting-turn]`);
      setRestoring({ ...entry, focusTab: !!fromTurn && !pending });
    },
  };
}

export function TaskReturn({ entry, onReturn, onUnavailable }: {
  entry: TaskOrigin;
  onReturn: () => void;
  onUnavailable: () => void;
}) {
  const t = useTranslations("shell");
  const [busy, setBusy] = useState(false);
  const request = useRef<TaskOrigin | undefined>(undefined);
  useEffect(() => () => { request.current = undefined; }, [entry]);
  const back = async () => {
    if (request.current) return;
    request.current = entry;
    setBusy(true);
    try {
      // The live session endpoint checks access but can lag bulk archive.
      // Read the persisted index as well and require an exact id match.
      const [source, index] = await Promise.all([
        getSession(entry.source), searchSessions(entry.source, { project_slug: entry.project }),
      ]);
      if (request.current !== entry) return;
      if (!index.ok) throw new Error("Session lookup failed");
      const listed = index.sessions.find(s => s.id === entry.source);
      if (!listed || listed.archived || source.archived) onUnavailable();
      else onReturn();
    } catch (error) {
      if (request.current !== entry) return;
      if (error instanceof Error && "ginnoStatus" in error && [403, 404, 410].includes(Number(error.ginnoStatus))) onUnavailable();
      else pushNotice("warn", t("taskReturn.retry"), { inbox: false });
    } finally {
      if (request.current === entry) { request.current = undefined; setBusy(false); }
    }
  };
  return <button type="button" data-task-return disabled={busy} onClick={back} title={entry.title}
    className="ui-action flex w-full min-w-0 shrink-0 items-center gap-2 border-b border-line bg-panel px-3 text-body text-muted hover:bg-card2 hover:text-txt [@media(pointer:coarse)]:min-h-[44px]">
    <ArrowLeft aria-hidden className="size-4 shrink-0" />
    <span className="shrink-0">{t("taskReturn.back")}</span>
    <span className="truncate">{entry.title}</span>
  </button>;
}
