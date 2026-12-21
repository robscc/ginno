"use client";

// AgentHome — 智能体首页（agent-product-review v1.3 P02 / P02-04，阶段 B）。
//
// 默认导出，props { agentId, onNew }（契约见 agents/panels.ts）。组名点进来落在这页：
// 显示职责、技能摘要、子智能体覆盖数、快捷任务（点卡片 = 以该文本开新对话，调用方
// 负责预填可编辑草稿）和该智能体本人的最近工作。只列绑定 agent_id 的个人主会话
// （排除团队 / 定时任务 / 子会话 / 已归档），其它智能体的会话不出现。
// 集成落点：ChatStream 的落地页在 store.agentHomeId 非空时渲染本组件（侧栏组名 /
// 设置「打开首页」进入）；「开始对话」与快捷任务把目标人留在草稿里并回到 composer，
// 快捷任务只预填可编辑文本——首次发送前不产生空会话（P02），本组件不调用 newSession。

import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useLocaleCtx } from "@/i18n/provider";
import { AgentIcon } from "@/components/icons";
import { useGinno } from "@/lib/store";
import { agentHex } from "@/lib/theme";
import { relTime } from "@/lib/utils";
import { countOverrides } from "@/lib/agents/agentDirectory";

/** 快捷任务：按角色只给通用、可编辑的起点；不含任何个人数据。 */
const QUICK: { key: string; zh: string; en: string }[] = [
  { key: "plan", zh: "帮我梳理今天要推进的三件事，并给出第一步。", en: "Outline the three things to push forward today and the first step." },
  { key: "review", zh: "回顾我最近的工作，指出风险与遗漏。", en: "Review my recent work and flag risks and gaps." },
  { key: "doc", zh: "把当前进展整理成一份可分享的简短总结。", en: "Turn the current progress into a short shareable summary." },
];

export function recentSessionsOf(
  sessions: { id: string; title?: string; agent_id: string | null; archived?: boolean; updated: number; type?: string; parent_session_id?: string | null }[],
  agentId: string,
  limit = 5,
) {
  return sessions
    .filter(
      (s) =>
        s.agent_id === agentId &&
        !s.archived &&
        !s.parent_session_id &&
        // 服务端普通个人主会话的 type 恒为 "main"（历史数据迁移后同）；quick 是旧快捷会话。
        // 其余（subagent/scheduled/team/workflow…）都是特殊子树，不进首页。
        (!s.type || s.type === "main" || s.type === "quick"),
    )
    .sort((a, b) => b.updated - a.updated)
    .slice(0, limit);
}

export default function AgentHome({
  agentId,
  onNew,
  onQuickTask,
}: {
  agentId: string;
  onNew: () => void;
  /** 快捷任务：以该文本预填草稿（可编辑），由调用方决定如何注入。 */
  onQuickTask?: (text: string) => void;
}) {
  const g = useGinno();
  const router = useRouter();
  const t = useTranslations("settings.agents.dir.home");
  const tc = useTranslations("settings.agents.dir");
  const agent = g.agents.find((a) => a.id === agentId) ?? null;
  const hex = agentHex(agent?.color);
  const recent = recentSessionsOf(g.sessions, agentId);
  // 快捷任务文案跟随应用 locale（设置里的语言，auto 已展开），不读 navigator.language：
  // 应用语言 zh-CN、浏览器 en-US 时曾整排英文（qa-shell D1）。
  const quickLang = useLocaleCtx().locale === "zh-CN" ? "zh" : "en";

  if (!agent) {
    // 身份失效 / 归档 / 被删：明确提示，不静默换成默认人（P02-03）。
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center px-6 text-sm text-muted" role="status">
        {tc("noMatch")}
      </div>
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[760px] flex-col gap-4 px-4 py-5" data-agent-home={agentId}>
      <header className="flex items-start gap-3">
        <span
          aria-hidden
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg"
          style={{ background: hex + "22", color: hex }}
        >
          <AgentIcon name={agent.icon} className="h-4 w-4" />
        </span>
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-body font-semibold text-txt">{agent.name}</h1>
          <p className="mt-0.5 text-body text-muted">{agent.description || tc("overview.noDuties")}</p>
          <p className="mt-1 text-xs text-faint">
            @{agent.id}
            {" · "}
            {t("overrides", { n: countOverrides(agent) })}
          </p>
        </div>
        <button
          type="button"
          onClick={onNew}
          className="min-h-ui-control shrink-0 rounded-lg bg-violet px-4 text-body font-medium text-white hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
        >
          {t("newChat")}
        </button>
      </header>

      <section aria-labelledby="agent-home-quick">
        <h2 id="agent-home-quick" className="text-body font-medium text-txt">
          {t("quick")}
        </h2>
        <ul className="mt-2 grid gap-2 sm:grid-cols-3">
          {QUICK.map((q) => (
            <li key={q.key}>
              <button
                type="button"
                onClick={() => (onQuickTask ? onQuickTask(quickLang === "zh" ? q.zh : q.en) : onNew())}
                data-quick-key={q.key}
                className="min-h-9 w-full rounded-lg border border-line px-3 py-1.5 text-left text-[13px] leading-relaxed text-muted transition-colors hover:border-violet/30 hover:text-txt focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
              >
                {quickLang === "zh" ? q.zh : q.en}
              </button>
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="agent-home-recent">
        <h2 id="agent-home-recent" className="text-body font-medium text-txt">
          {t("recent")}
        </h2>
        {recent.length === 0 ? (
          <p className="mt-2 text-body text-faint">{t("noRecent")}</p>
        ) : (
          <ul className="mt-2 divide-y divide-line rounded-lg border border-line">
            {recent.map((s) => (
              <li key={s.id}>
                <button
                  type="button"
                  onClick={() => {
                    g.setActiveSession(s.id);
                    router.push("/");
                  }}
                  className="flex min-h-9 w-full items-center gap-3 px-3 py-1.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet/60"
                >
                  <span className="min-w-0 flex-1 truncate text-[13px] text-txt">{s.title || s.id}</span>
                  <span className="shrink-0 text-xs text-faint">{relTime(s.updated)}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
