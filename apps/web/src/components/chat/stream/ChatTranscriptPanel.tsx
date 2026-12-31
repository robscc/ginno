"use client";

// ChatTranscriptPanel — 会话转录面板（自 ChatStream.tsx 机械拆出，行为逐字
// 一致）：FindBar + 滚动容器（滚轮/触摸/键盘滚动意图）+ 历史三态 +
// TranscriptList + 委托回执/进度卡 + mcp app 活动行 + 运行卡片 + 跳到底部。

import { ArrowDown, Link2 } from "lucide-react";
import { useTranslations } from "next-intl";
import type { Dispatch, SetStateAction } from "react";
import { CHAT_COL } from "../columnWidth";
import { FindBar } from "./FindBar";
import { TranscriptList } from "./TranscriptList";
import { LiveRunBlock } from "../RunBlocks";
import { DelegatedFeedbackCards } from "../delegated/DelegatedFeedback";
import { DelegatedProgressCards } from "../delegated/DelegatedProgressCard";
import type { SessionGuidance } from "../delegated/DelegatedGuideDialog";
import type { useDelegatedWorkspace } from "../delegated/useDelegatedWorkspace";
import type { useSessionFind } from "./useSessionFind";
import type { useTranscriptViewport } from "./useTranscriptViewport";
import type { useRunActions } from "../useRunActions";
import type { HistoryLoadStatus } from "../engine/history";
import type { ChatMsg, SendPayload } from "../streamCore";
import type { WorkflowRun } from "@/lib/types";

type Viewport = ReturnType<typeof useTranscriptViewport>;
type Find = ReturnType<typeof useSessionFind>;
type RunActions = ReturnType<typeof useRunActions>;
type Delegated = ReturnType<typeof useDelegatedWorkspace>;
type TL = React.ComponentProps<typeof TranscriptList>;

export function ChatTranscriptPanel({
  sessionFind, scrollRef, innerRef, stickRef, resetTranscriptWindowRef, transcriptScrollInputRef,
  trackScrollPosition, handleTranscriptScrollInput, transcriptTouchY, noteScrollInput,
  hasLater, showJumpLatest, jumpToLatest, unread,
  historyStatus, canConfirmReading, sessionId, retryInitialHistory, retryTailHistory, sourceMessages, messages, projection, session,
  liveId, running, compacting, serverRunning, wsStatus, parked,
  decideSubagentPlan, answerQuestion, editResend, dismissFailed, retryFailed, retryError,
  retryFromCheckpoint, dismissContextChip, onWindowEndChange, hasOlderHistory, loadHistory,
  attemptSend, delegated, setGuidance, appActivity, runs,
  cancelRun, pauseRun, continueRun, retryRun, retryRunFromCheckpoint, setConfirmDelRun,
}: {
  sessionFind: Find;
  scrollRef: Viewport["scrollRef"];
  innerRef: Viewport["innerRef"];
  stickRef: Viewport["stickRef"];
  resetTranscriptWindowRef: Viewport["resetTranscriptWindowRef"];
  transcriptScrollInputRef: { current: ((forward?: boolean, home?: boolean) => void) | null };
  trackScrollPosition: Viewport["trackScrollPosition"];
  handleTranscriptScrollInput: (el: HTMLDivElement, forward: boolean) => void;
  transcriptTouchY: { current: number | null };
  noteScrollInput: Viewport["noteScrollInput"];
  hasLater: boolean;
  showJumpLatest: boolean;
  unread: boolean;
  jumpToLatest: () => void;
  historyStatus: HistoryLoadStatus;
  canConfirmReading: TL["canConfirmReading"];
  sessionId: string | undefined;
  retryInitialHistory: (sid: string) => void;
  retryTailHistory: (sid: string) => void;
  sourceMessages: ChatMsg[];
  messages: TL["messages"];
  projection: TL["projection"];
  session: TL["session"];
  liveId: TL["liveId"];
  running: TL["running"];
  compacting: TL["compacting"];
  serverRunning: TL["serverRunning"];
  wsStatus: TL["wsStatus"];
  parked: TL["parked"];
  decideSubagentPlan: TL["decideSubagentPlan"];
  answerQuestion: TL["answerQuestion"];
  editResend: TL["editResend"];
  dismissFailed: TL["dismissFailed"];
  retryFailed: TL["retryFailed"];
  retryError: TL["retryError"];
  retryFromCheckpoint: TL["retryFromCheckpoint"];
  dismissContextChip: TL["dismissContext"];
  onWindowEndChange: TL["onWindowEndChange"];
  hasOlderHistory: TL["hasOlderHistory"];
  loadHistory: TL["loadHistory"];
  attemptSend: (sid: string, payload: SendPayload, userMsgId?: string, fromComposer?: boolean) => void;
  delegated?: Delegated;
  setGuidance: (v: { client: NonNullable<Delegated["surface"]["client"]>; selection: SessionGuidance }) => void;
  appActivity: string | null | undefined;
  runs: WorkflowRun[];
  cancelRun: RunActions["cancelRun"];
  pauseRun: RunActions["pauseRun"];
  continueRun: RunActions["continueRun"];
  retryRun: RunActions["retryRun"];
  retryRunFromCheckpoint: RunActions["retryRunFromCheckpoint"];
  setConfirmDelRun: Dispatch<SetStateAction<string | null>>;
}) {
  const tc = useTranslations("chat");
  const delegatedClient = delegated?.surface.client;
  return (
    <>
      <FindBar state={sessionFind} />
      <div
        ref={scrollRef}
        data-chat-scroll
        tabIndex={-1}
        onScroll={(event) => {
          trackScrollPosition(event.currentTarget);
          transcriptScrollInputRef.current?.();
        }}
        onPointerDown={(event) => {
          const el = event.currentTarget;
          // Scrollbar drags have no wheel, touch or keyboard event.
          if (event.target === el && event.clientX >= el.getBoundingClientRect().right - 16) {
            handleTranscriptScrollInput(el, false);
          }
        }}
        onWheel={(event) => {
          if (event.deltaY && !event.ctrlKey) handleTranscriptScrollInput(event.currentTarget, event.deltaY > 0);
        }}
        onTouchStart={(event) => { transcriptTouchY.current = event.touches[0]?.clientY ?? null; }}
        onTouchMove={(event) => {
          const previous = transcriptTouchY.current;
          const current = event.touches[0]?.clientY ?? null;
          transcriptTouchY.current = current;
          if (previous !== null && current !== null && previous !== current) {
            handleTranscriptScrollInput(event.currentTarget, current < previous);
          }
        }}
        onKeyDown={(event) => {
          if (event.target !== event.currentTarget &&
              !(event.target instanceof HTMLElement && event.target.hasAttribute("data-find-row"))) return;
          if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) {
            if (event.key === "Home" && !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey) {
              event.preventDefault();
              noteScrollInput(event.currentTarget, false);
              transcriptScrollInputRef.current?.(false, true);
              event.currentTarget.scrollTop = 0;
              return;
            }
            handleTranscriptScrollInput(event.currentTarget, ["ArrowDown", "PageDown", "End"].includes(event.key) ||
              (event.key === " " && !event.shiftKey));
          }
        }}
        className="flex-1 overflow-y-auto overscroll-contain px-6 py-6"
      >
        <div ref={innerRef} className={`${CHAT_COL} flex flex-col gap-5`}>
          {historyStatus.kind === "loading" && (
            <p role="status" className="py-4 text-center text-sm text-muted">
              {tc("history.loadingInitial")}
            </p>
          )}
          {historyStatus.kind === "failed" && (
            <div className="flex flex-wrap items-center justify-center gap-2 rounded-md border border-line2 px-3 py-2 text-sm">
              <p role="alert" className="text-muted">
                {historyStatus.error.kind === "http"
                  ? tc("history.initialHttpError", { status: historyStatus.error.status })
                  : historyStatus.error.kind === "connection"
                    ? tc("history.initialConnectionError")
                    : tc("history.initialInvalidResponse")}
              </p>
              <button
                type="button"
                onClick={() => { if (sessionId) retryInitialHistory(sessionId); }}
                className="rounded-md border border-line2 px-2 py-1 text-txt hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
              >
                {tc("history.retryInitial")}
              </button>
            </div>
          )}
          {historyStatus.kind === "ready" && !historyStatus.tail && sourceMessages.length === 0 && (
            <div className="py-16 text-center text-sm text-faint">
              {tc("empty.start")}
            </div>
          )}

          <TranscriptList
            key={sessionId}
            messages={messages}
            projection={projection}
            session={session}
            liveId={liveId}
            running={running}
            compacting={compacting}
            serverRunning={serverRunning}
            wsStatus={wsStatus}
            parked={parked}
            decideSubagentPlan={decideSubagentPlan}
            answerQuestion={answerQuestion}
            editResend={editResend}
            dismissFailed={dismissFailed}
            retryFailed={retryFailed}
            retryError={retryError}
            retryFromCheckpoint={retryFromCheckpoint}
            dismissContext={dismissContextChip}
            scrollRef={scrollRef}
            stickRef={stickRef}
            resetTranscriptWindowRef={resetTranscriptWindowRef}
            transcriptScrollInputRef={transcriptScrollInputRef}
            onWindowEndChange={onWindowEndChange}
            hasOlderHistory={hasOlderHistory}
            canConfirmReading={canConfirmReading}
            unread={unread}
            readingReady={historyStatus.kind === "ready" && (!historyStatus.tail || historyStatus.tail === "recovered")}
            loadHistory={loadHistory}
            sendSessionText={(sid, text) => attemptSend(sid, { text, images: [], files: [], mentions: [], agentId: null })}
            delegationActions={delegatedClient && delegated ? {
              mandates: delegated.surface.state.mandates,
              guide: (selection) => setGuidance({ client: delegatedClient, selection }),
            } : undefined}
          />

          {historyStatus.kind === "ready" && historyStatus.tail && !running && !liveId && (
            <div className="flex flex-wrap items-center justify-center gap-2 text-body text-muted">
              <span role="status">{tc(`history.${historyStatus.tail}`)}</span>
              {historyStatus.tail === "failed" && (
                <button type="button" onClick={() => { if (sessionId) retryTailHistory(sessionId); }}
                  className="shrink-0 rounded-md border border-line2 px-2 py-1 text-txt hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet">
                  {tc("history.retryTail")}
                </button>
              )}
            </div>
          )}

          {delegatedClient && delegated && <DelegatedFeedbackCards snapshots={delegated.surface.state.mandates}
            client={delegatedClient} pending={delegated.surface.state.pending} error={Boolean(delegated.surface.state.error)} />}

          {delegatedClient && delegated && <DelegatedProgressCards snapshots={delegated.surface.state.mandates}
            client={delegatedClient} pending={delegated.surface.state.pending} />}

          {appActivity && (
            <p role="status" className="my-2 flex items-center justify-center gap-1.5 text-xs text-muted">
              <Link2 className="h-3.5 w-3.5 shrink-0 text-violet" aria-hidden />
              {tc("mcpApp.chatActivity", { app: appActivity })}
            </p>
          )}
          {runs.map((r) => (
            <LiveRunBlock
              key={r.id}
              run={r}
              onCancel={cancelRun}
              onPause={pauseRun}
              onContinue={continueRun}
              onRetry={retryRun}
              onRetryFromCheckpoint={retryRunFromCheckpoint}
              onDelete={(id) => setConfirmDelRun(id)}
            />
          ))}

        </div>
      </div>
      {(hasLater || showJumpLatest) && (
        <button
          aria-label={tc("jumpLatest")}
          aria-description={unread ? tc("newContent") : undefined}
          onClick={(event) => {
            if (event.currentTarget === document.activeElement) scrollRef.current?.focus({ preventScroll: true });
            jumpToLatest();
          }}
          className="absolute bottom-3 left-1/2 z-10 flex min-h-ui-control min-w-ui-action -translate-x-1/2 justify-center [@media(pointer:coarse)]:min-h-ui-touch [@media(pointer:coarse)]:min-w-ui-touch items-center gap-1.5 rounded-full border border-line2 bg-card px-3 py-1.5 text-xs text-muted shadow-lg hover:text-txt"
        >
          <ArrowDown className="h-3.5 w-3.5 shrink-0" />
          {unread && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-violet" aria-hidden="true" />}
          <span className="max-[400px]:sr-only">{tc("jumpLatest")}</span>
        </button>
      )}
    </>
  );
}
