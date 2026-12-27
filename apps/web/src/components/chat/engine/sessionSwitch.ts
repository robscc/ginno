"use client";

// sessionSwitch — 会话切换编排（自 useChatStreamEngine.ts 机械拆出，行为逐字
// 一致）：草稿槽保存/恢复（含首页按人隔离的 draft:<agentId> 槽）、待挂载
// 附件搬运、connectSession/历史加载、显示态从 refs → React state 同步。

import { useEffect } from "react";
import { draftSlotOf, HOME_SLOT, isDraftSlot } from "../useChatStreamEngine";
import { pruneMentions } from "@/components/chat/commandMenu";
import { saveTabText, readTabText } from "./tabText";
import type { Attachment, ChatMsg, FileAttachment } from "../streamCore";
import type { ResolvedMention } from "@/components/chat/commandMenu";
import { HISTORY_LOADING } from "./history";
import type { WorkflowRun } from "@/lib/types";
import type { createDisplayScheduler } from "./handle";
import type { SessionResourceManager } from "@/lib/sessionResources";
import type { EngineCtx } from "./ctx";

type DraftCache = Record<string, {
  input: string; attachments: Attachment[]; files?: FileAttachment[]; mentions?: ResolvedMention[];
  target?: string | null; mounts?: { ids: string[]; primary: string | null };
  pendingDocs?: Array<{ file: File; tmpId: string }>;
  pendingPaths?: Array<{ path: string; tmpId: string }>;
}>;

export function useSessionDraftSwitch({
  ctx,
  draftCacheRef,
  display,
  displayedRunsRef,
  resources,
  confirmBackgroundRows,
  connectSession,
  loadInitialHistory,
  appendDevSwapResult,
  EMPTY_MESSAGES,
  EMPTY_RUNS,
}: {
  ctx: EngineCtx;
  draftCacheRef: { current: DraftCache };
  display: ReturnType<typeof createDisplayScheduler>;
  displayedRunsRef: { current: { source: WorkflowRun[]; snapshot: WorkflowRun[] } };
  resources: SessionResourceManager;
  confirmBackgroundRows: (sid: string) => void;
  connectSession: (sid: string) => void;
  loadInitialHistory: (sid: string) => void;
  appendDevSwapResult: () => void;
  EMPTY_MESSAGES: ChatMsg[];
  EMPTY_RUNS: WorkflowRun[];
}) {
  const {
    g, session, input, attachments, fileAttachments, target,
    setTranscript, setRuns, setLiveId, setPermission, setPropose, setStreamAgent,
    setServerRunning, setCompaction, setInput, setAttachments, setTarget, setMenu,
    setFileAttachments, connectRef, mentionsRef, pendingDocsRef,
    pendingPathsRef, prevSlotRef, curSessionIdRef, liveIdRef, syncDisplay,
    uploadOneDoc, attachOne, historyRef,
  } = ctx;

  // When the active session changes: save draft, restore draft, connect socket,
  // load history, and sync display state from refs → React state.
  // 首页草稿槽（agent 方案 P01-01/P02：切换入口不丢未发草稿）：没选人时是
  // 唯一的 HOME_SLOT；侧栏从某人名下进入时是按人隔离的 `draft:<agentId>` 槽，
  // 文本、附件与待挂载目录都随槽走，互不串。
  const draftSlot = session?.id ?? (g.draftAgentId ? draftSlotOf(g.draftAgentId) : HOME_SLOT);
  const tabDraftId = session && (!session.type || session.type === "main") && !session.remote_peer
    ? session.id : null;
  // Run before the slot transition below. During a switch input still belongs
  // to the previous slot, so never write it into the destination session.
  useEffect(() => {
    if (tabDraftId && prevSlotRef.current === tabDraftId) saveTabText(tabDraftId, input);
  }, [tabDraftId, input]);
  useEffect(() => {
    const sid = session?.id ?? null;
    // Draft slots include the landing home so ⌘N → type → open session → ⌘N
    // round-trips keep the text.
    const prevSlot = prevSlotRef.current;
    const nextSlot = draftSlot;

    // Save outgoing draft (before any early return)
    if (prevSlot && prevSlot !== nextSlot) {
      draftCacheRef.current[prevSlot] = {
        input,
        attachments,
        files: fileAttachments,
        mentions: pruneMentions(
          mentionsRef.current[isDraftSlot(prevSlot) ? "" : prevSlot] ?? [],
          input,
        ),
        ...(isDraftSlot(prevSlot) ? { target } : {}),
      };
      // 首页槽 → 另一首页槽：待上传的延迟附件跟着旧草稿回旧槽，不串进另一人的
      // 新草稿（P03-05：从研究员名下新建不带原附件）。落进会话时不在这里存——
      // 它们随用户进入该会话（下方 isDraftSlot(prevSlot) && sid 分支）。
      if (isDraftSlot(nextSlot)) {
        draftCacheRef.current[prevSlot].pendingDocs = pendingDocsRef.current;
        draftCacheRef.current[prevSlot].pendingPaths = pendingPathsRef.current;
        pendingDocsRef.current = [];
        pendingPathsRef.current = [];
      }
      setInput("");
      setAttachments([]);
      setFileAttachments([]); // file chips belong to their session's draft, never leak across
      setTarget(null);
      setMenu(null); // menu is composer-global state; never leak across sessions
      // Deferred home attachments follow the user into the session they land
      // in: start the uploads now so the chips flip to ready instead of
      // blocking sends forever (they can only flush into a real session).
      if (isDraftSlot(prevSlot) && sid) {
        const docs = pendingDocsRef.current;
        pendingDocsRef.current = [];
        const natives = pendingPathsRef.current;
        pendingPathsRef.current = [];
        // The chips ride along too: move them from the home draft into the
        // landing session's draft so the restore below shows them (upload
        // completions target sid and flip them ready there). pendingRefs are
        // the source of truth — the home-creating send (ChatStream) drains
        // them itself, so merging by those ids can't resurrect sent chips.
        const pendingIds = new Set([
          ...docs.map((d) => d.tmpId),
          ...natives.map((n) => n.tmpId),
        ]);
        const home = draftCacheRef.current[prevSlot];
        if (home?.files?.length && pendingIds.size) {
          const moving = home.files.filter((f) => pendingIds.has(f.id));
          const d = draftCacheRef.current[sid] ?? (draftCacheRef.current[sid] = {
            input: "", attachments: [],
          });
          d.files = [...(d.files ?? []), ...moving];
          home.files = home.files.filter((f) => !pendingIds.has(f.id));
        }
        for (const d of docs) void uploadOneDoc(sid, d.file, d.tmpId);
        for (const n of natives) void attachOne(sid, n.path, n.tmpId);
      }
    }
    if (prevSlot && prevSlot !== nextSlot && !isDraftSlot(prevSlot)) confirmBackgroundRows(prevSlot);
    prevSlotRef.current = nextSlot;
    display.cancel();

    if (!session || !sid) {
      curSessionIdRef.current = null;
      resources.setActive(null);
      // Home is its own display slot: the last displayed session's liveness
      // state must NOT leak into it. ChatStream derives running/parked from
      // these mirrored states, and with curSessionIdRef null every background
      // syncDisplay() is a no-op — leaving them stale would keep the home
      // send button disabled long after the user left that session (and no
      // event ever heals it while home is shown). Per-session refs
      // (storeRef/liveBySessionRef/permsRef/…) stay untouched; re-entering a
      // session re-syncs everything via syncDisplay(sid).
      setTranscript(null, EMPTY_MESSAGES, HISTORY_LOADING);
      displayedRunsRef.current = { source: EMPTY_RUNS, snapshot: EMPTY_RUNS };
      setRuns(EMPTY_RUNS);
      setLiveId(null);
      liveIdRef.current = null;
      setPermission(null);
      setPropose(null);
      setStreamAgent(null);
      setServerRunning(false);
      setCompaction(null);
      if (draftSlot !== HOME_SLOT) {
        // 按人隔离的草稿槽：没有草稿就是干净的新草稿（不带入别人的文本、
        // 附件或目录——P03-05「原会话、草稿、附件、目录不随之带入」）。
        const own = draftCacheRef.current[draftSlot];
        setInput(own?.input ?? "");
        setAttachments(own?.attachments ?? []);
        setFileAttachments(own?.files ?? []);
        setTarget(own?.target ?? null);
        pendingDocsRef.current = own?.pendingDocs ?? [];
        pendingPathsRef.current = own?.pendingPaths ?? [];
        return;
      }
      const draft = draftCacheRef.current[HOME_SLOT];
      if (draft) {
        setInput(draft.input);
        setAttachments(draft.attachments);
        setFileAttachments(draft.files ?? []);
        pendingDocsRef.current = draft.pendingDocs ?? [];
        pendingPathsRef.current = draft.pendingPaths ?? [];
      }
      // 手选身份随草稿恢复；已发送的草稿由 createAndSend 清掉 target → 回到默认目标。
      if (draft) setTarget(draft.target ?? null);
      return;
    }

    curSessionIdRef.current = sid;
    resources.setActive(sid);
    connectRef.current = () => connectSession(sid);

    connectSession(sid);

    const history = historyRef.current.get(sid);
    if (!history?.page && !history?.initial) loadInitialHistory(sid);
    appendDevSwapResult();

    // Load the session's goal snapshot for the TopBar chip (goal-design.md).
    // Live updates then arrive via goal.updated / goal.cleared WS events.
    g.loadGoal(sid);
    // 任务清单（plan-orchestration §2/P3）：同款——打开时 REST 拉取，之后
    // plan.updated WS 事件实时刷。
    g.loadPlans(sid);
    // AgentTeam：@ 投递菜单可见范围需要 teams（team.changed 事件持续回流）。
    void g.reloadTeams();

    // Restore draft if any (mentions re-pruned against the restored text so a
    // token the user deleted before switching stays deleted)
    const draft = draftCacheRef.current[sid];
    if (!draft && tabDraftId) setInput(readTabText(tabDraftId));
    if (draft) {
      setInput(draft.input);
      setAttachments(draft.attachments);
      // File chips come back with the draft too — a recalled steer parked in
      // this session's draft must reappear, not vanish.
      setFileAttachments(draft.files ?? []);
      mentionsRef.current[sid] = pruneMentions(draft.mentions ?? [], draft.input);
    }

    syncDisplay(sid);
  // draftSlot 进依赖：首页内切换草稿人（侧栏组名 / 首页「问 X」chip）也走同一份
  // 「存回旧槽、从新槽恢复」。此前只盯 session.id，dev → research 两段首页草稿
  // 之间不触发，原附件 / 文本被带进另一人的新草稿（P03-05 独立另开，qa-shell 复核）。
  // 会话内 draftSlot 恒等于 session.id，不会多跑。
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.id, draftSlot]);


  return { draftSlot, tabDraftId };
}
