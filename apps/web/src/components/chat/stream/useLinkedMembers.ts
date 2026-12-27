"use client";

// useLinkedMembersSync — @session/@result 候选（LinkedSessionsChip 同款投影，
// mention 菜单数据源）的拉取 effect（自 ChatStream.tsx 机械拆出，行为逐字
// 一致）：会话切换拉一次 + 30s 静默刷新（菜单打字路径只读 state，绝不发请求）。

import { useEffect, type Dispatch, type SetStateAction } from "react";
import { getLinkedSessions } from "@/lib/api/sessions";
import type { LinkedMentionEntry } from "@/components/chat/commandMenu";

export function useLinkedMembersSync(
  sessionId: string | undefined,
  setLinkedMembers: Dispatch<SetStateAction<LinkedMentionEntry[]>>,
) {
  // @session/@result 候选拉取（见上 state 注释）。
  useEffect(() => {
    if (!sessionId) return;
    let alive = true;
    const sid = sessionId;
    const pull = async () => {
      try {
        const r = await getLinkedSessions(sid);
        if (!alive || !r?.ok) return;
        setLinkedMembers(
          (r.members ?? []).map((m) => ({
            id: m.id,
            title: m.title,
            type: m.type,
            rel: m.rel,
            liveStatus: m.live_status,
          })),
        );
      } catch {
        /* sidecar 不可达：保留上次候选 */
      }
    };
    void pull();
    const t = setInterval(() => void pull(), 30_000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [sessionId, setLinkedMembers]);
}
