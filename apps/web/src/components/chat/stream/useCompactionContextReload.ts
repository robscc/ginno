"use client";

// useCompactionContextReload — 压缩结束（compacting true→false）后立刻按持久
// 用量重取上下文口径并让建议重拉一次（自 ChatStream.tsx 机械拆出，行为逐字
// 一致）。state/ref 仍由 ChatStream 持有（useSuggestions 读 contextReload）。

import { useEffect } from "react";
import * as api from "@/lib/runtime";
import type { ContextState } from "@/lib/types";

export function useCompactionContextReload({
  compacting,
  sessionId,
  onContextChange,
  setContextReload,
  wasCompactingRef,
}: {
  compacting: boolean;
  sessionId: string | undefined;
  onContextChange?: (c: ContextState) => void;
  setContextReload: (v: (n: number) => number) => void;
  wasCompactingRef: { current: boolean };
}) {
  useEffect(() => {
    const was = wasCompactingRef.current;
    wasCompactingRef.current = compacting;
    const sid = sessionId;
    if (!was || compacting || !sid) return;
    setContextReload((n) => n + 1);
    void api
      .getSessionUsage(sid)
      .then((r) => {
        const ctx = (r as { context?: ContextState | null } | null)?.context;
        if (ctx) onContextChange?.(ctx);
      })
      .catch(() => {
        /* 下一次 usage 帧会校正 */
      });
  }, [compacting, sessionId, onContextChange]);
}
