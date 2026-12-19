"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { Loader2 } from "lucide-react";
import * as api from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import { AgentPicker } from "@/components/instincts/AgentPicker";
import { teamMemberCandidates, type TeamMemberGroup } from "@/components/shell/instinctsHref";
import { InstinctsPage } from "@/components/instincts/InstinctsPage";

/** 本能（instincts）管理页（docs/instincts-design.md §11，P0 只读+增删改）。
 *  入口在侧边栏 footer「本能」（BETA）。
 *
 *  P12（agent-product-review §8.1）：本能不能按智能体隔离，深链
 *  `/instincts?agent_id=<id>`。缺身份时先让人选——不猜默认人、不展示全库；
 *  选人只是改 URL 查询参数（零会话 PATCH）。
 *
 *  P12-04 团队入口：`/instincts?team=1`（侧栏在团队空间不带个人 id）→ 先列
 *  团队成员让人选，选谁就进谁的个人管理页；团队没有成员 → 提示先添加成员。 */
export default function InstinctsRoutePage() {
  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-y-auto" data-instincts-page>
      <Suspense fallback={null}>
        <InstinctsRoute />
      </Suspense>
    </div>
  );
}

function InstinctsRoute() {
  const t = useTranslations("instincts");
  const params = useSearchParams();
  const router = useRouter();
  const raw = params.get("agent_id") ?? "";
  const teamMode = params.get("team") === "1";
  const [agents, setAgents] = useState<AgentConfig[]>([]);
  const [teams, setTeams] = useState<TeamMemberGroup[] | undefined>(undefined);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    const jobs: Promise<unknown>[] = [
      api
        .listAgents()
        .then((list) => alive && setAgents(list))
        .catch(() => {}),
    ];
    if (teamMode) {
      // 团队入口：只取团队成员；拉失败按「没有成员」处理（绝不回退到全部角色）。
      jobs.push(
        api
          .listTeams()
          .then((r) => alive && setTeams(teamMemberCandidates(r.teams ?? [])))
          .catch(() => alive && setTeams([])),
      );
    }
    void Promise.all(jobs).finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, [teamMode]);

  const pick = (id: string) => {
    // 只换管理对象：router.replace 改查询参数，不触发任何会话/智能体写入。
    router.replace(api.instinctsHref(id));
  };

  // 身份无效（已删除/拼错）→ 回到选人，不回退到「第一个智能体」接管。
  const valid = raw && (loading || agents.some((a) => a.id === raw));
  if (valid) {
    return <InstinctsPage agentId={raw} onSwitchAgent={() => pick("")} />;
  }
  if (loading || (teamMode && teams === undefined)) {
    return (
      <div className="flex items-center gap-2 px-8 py-10 text-sm text-faint">
        <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
      </div>
    );
  }
  // 已指定管理对象时仍带着 team=1：保留该参数，便于「切换智能体」回到团队成员选择。
  const pickFromTeam = (id: string) => router.replace(`${api.instinctsHref(id)}&team=1`);
  if (teamMode && valid) {
    return <InstinctsPage agentId={raw} onSwitchAgent={() => router.replace("/instincts?team=1")} />;
  }
  return (
    <AgentPicker
      agents={agents}
      loading={loading}
      onPick={teamMode ? pickFromTeam : pick}
      teams={teamMode ? (teams ?? []) : undefined}
    />
  );
}
