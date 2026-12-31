// 11-context — 上下文公告（updated/microcompacted/compacting/compacted）与
// history.cleared。等价迁移自 handle() switch（批次 6-2），case 体逐字一致。

import type { EngineCtx } from "../ctx";
import type { ServerEvent } from "./types";
import { clearContextActivity, recordContextFrame } from "@/lib/contextActivity";
import { compactionAfterFrame } from "../../compactionState";
import { flushSteerQueue } from "../steer";
import { pushNotice } from "@/lib/notice";

export function onContextUpdated(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  const visible = recordContextFrame(sid, ev);
  if (!visible.length || ctx.activeSidRef.current !== sid) return;
  const text = visible
    .map((change) => ctx.i18nRef.current.evText(change as unknown as Record<string, unknown>, change.summary))
    .filter(Boolean)
    .join("\n");
  if (!text) return;
  pushNotice("info", text, {
    source: "general",
    inbox: false,
    dedupeKey: `context-event:${sid}:${text}`,
  });
}

export function onContextMicrocompacted(_ctx: EngineCtx, sid: string, ev: ServerEvent) {
  recordContextFrame(sid, ev);
}

export function onContextCompacting(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  const activity = compactionAfterFrame(ctx.compactionRef.current[sid] ?? null, ev);
  ctx.compactionRef.current[sid] = activity;
  if (!activity && ev.event === "context.compacting" && ev.stage === "done" &&
      !ctx.serverRunningRef.current[sid] && !ctx.busyBySessionRef.current[sid] &&
      !ctx.liveBySessionRef.current[sid] && ctx.steerQ.itemsFor(sid)?.length) {
    flushSteerQueue(ctx, sid);
  }
}

export function onContextCompacted(ctx: EngineCtx, sid: string, ev: ServerEvent) {
  onContextCompacting(ctx, sid, ev);
  recordContextFrame(sid, ev);
  ctx.syncDisplay(sid);
}

export function onHistoryCleared(ctx: EngineCtx, sid: string) {
  clearContextActivity(sid);
  // 清空转录并重置流状态，后续 context.updated 仅写入上下文动态。
  ctx.storeRef.current[sid] = [];
  ctx.compactionRef.current[sid] = null;
  ctx.liveBySessionRef.current[sid] = null;
  ctx.streamAgentRef.current[sid] = null;
  ctx.busyBySessionRef.current[sid] = false;
  ctx.orphanStreamRef.current[sid] = false;
  ctx.retryNoticeRef.current[sid] = null;
  ctx.syncDisplay(sid);
}
