"use client";

// AgentTeam 全局徽标（backlog P1-17，设计 §5.3.1 三级上卷的导航层）。
//
// 集成前这段轮询写在 SidebarFooter 的 /team 链接里；P01 把团队入口上移为侧栏顶部
// 「智能体｜团队」同级页签后，页脚链接删除（两个 a[href="/team"] 会让入口、
// 可访问名称和 e2e 选择器都重复），徽标随之挂到顶部页签——数据源与轮询节奏不变：
// GET /api/teams/badge 直读持久化态，5s 一拉，失败保持旧值（sidecar 未起不闪徽标）。
import { useEffect, useState } from "react";
import { BASE } from "@/lib/runtime";

export interface TeamBadge {
  needs: number;
  blocked: number;
  done_unread: number;
}

export function useTeamBadge(): TeamBadge | null {
  const [teamBadge, setTeamBadge] = useState<TeamBadge | null>(null);
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const r = await fetch(`${BASE}/teams/badge`);
        const d = (await r.json()) as Partial<TeamBadge> & { ok?: boolean };
        if (alive && d.ok) {
          // 空闲治理（2026-11-15）：5s 轮询数值不变保引用 bailout，避免
          // 每 5s 新对象触发重渲染。
          const needs = d.needs ?? 0;
          const blocked = d.blocked ?? 0;
          const done_unread = d.done_unread ?? 0;
          setTeamBadge((prev) =>
            prev && prev.needs === needs && prev.blocked === blocked && prev.done_unread === done_unread
              ? prev
              : { needs, blocked, done_unread },
          );
        }
      } catch {
        /* sidecar 未起——徽标保持 */
      }
    };
    void poll();
    const id = setInterval(poll, 5000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);
  return teamBadge;
}
