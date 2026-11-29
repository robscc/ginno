// 11-context — 上下文公告（updated/microcompacted/compacting/compacted）与
// history.cleared。等价迁移自 handle() switch（批次 6-2），case 体逐字一致。

import type { EngineCtx } from "../ctx";
import type { ServerEvent } from "./types";
import type { Block } from "@/components/chat/blocks";
import { clearContextActivity, recordContextFrame } from "@/lib/contextActivity";
import { mid } from "../../streamCore";
import { flushSteerQueue } from "../steer";

export function onContextUpdated(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  const visible = recordContextFrame(sid, ev);
  if (!visible.length) return;
  const rows = visible.map((change): Block => ({
    kind: "context", text: change.summary, i18n_key: change.i18n_key, params: change.params,
  }));
  ctx.storeRef.current[sid] = [
    ...(ctx.storeRef.current[sid] ?? []),
    { id: mid(), role: "system" as const, blocks: rows },
  ];
  ctx.syncDisplay(sid);
}

export function onContextMicrocompacted(_ctx: EngineCtx, sid: string, ev: ServerEvent) {
  recordContextFrame(sid, ev);
}

export type CompactionStage = "summarizing" | "writing";

export function compactionStageAfterFrame(stage: CompactionStage | null, ev: ServerEvent): CompactionStage | null {
  if (ev.event === "context.compacting") {
    if (ev.stage === "done") return null;
    return ev.stage === "writing" ? "writing" : "summarizing";
  }
  if (ev.event === "turn.state") {
    if (ev.compacting === false) return null;
    if (ev.compacting === true) {
      if (ev.compaction_stage === "writing" || ev.compaction_stage === "summarizing") return ev.compaction_stage;
      return stage ?? "summarizing";
    }
  }
  return ev.event === "context.compacted" ? null : stage;
}

export function onContextCompacting(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  ctx.compactStageRef.current[sid] = compactionStageAfterFrame(ctx.compactStageRef.current[sid] ?? null, ev);
  if (ev.event === "context.compacting" && ev.stage === "done" &&
      !ctx.serverRunningRef.current[sid] && !ctx.busyBySessionRef.current[sid] &&
      !ctx.liveBySessionRef.current[sid] && ctx.steerQ.itemsFor(sid)?.length) {
    flushSteerQueue(ctx, sid);
  }
}

export function onContextCompacted(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  onContextCompacting(ctx, sid, ev);
  // History compaction announcement (E3) — always visible.
  const n = Number(ev.compacted_messages ?? 0);
  ctx.storeRef.current[sid] = [
    ...(ctx.storeRef.current[sid] ?? []),
    {
      id: mid(),
      role: "system" as const,
      blocks: [
        {
          kind: "context",
          text: `Conversation compacted: ${n} older messages were replaced with a summary; recent messages are kept verbatim.`,
          i18n_key: "chat.context.compacted",
          params: { n },
        },
      ],
    },
  ];
  ctx.syncDisplay(sid);
}

export function onHistoryCleared(ctx: EngineCtx, sid: string) {
  clearContextActivity(sid);
  // /clear 已把 checkpoint 的 messages 清空：本地 transcript 整体丢弃，
  // 流式状态一并复位（ensureLive 会在空 store 上为紧随其后的 /clear
  // 收据 notice 新开一个气泡，作为新对话的第一条）。
  ctx.storeRef.current[sid] = [];
  ctx.compactStageRef.current[sid] = null;
  ctx.liveBySessionRef.current[sid] = null;
  ctx.streamAgentRef.current[sid] = null;
  ctx.busyBySessionRef.current[sid] = false;
  ctx.orphanStreamRef.current[sid] = false;
  ctx.retryNoticeRef.current[sid] = null;
  ctx.syncDisplay(sid);
}
