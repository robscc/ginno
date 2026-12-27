"use client";

import { useState, type ReactNode } from "react";
import { ArrowDownUp } from "lucide-react";
import { useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import { useGinno } from "@/lib/store";
import type { AgentConfig, ContextState, SessionMeta, SessionUsage } from "@/lib/types";
import { agentHex } from "@/lib/theme";
import { fmtTokens } from "@/lib/format";
import { AgentIcon } from "@/components/icons";
import { GoalChip } from "./GoalChip";
import { RemotePeerBadge } from "./RemotePeerBadge";
import { ContextFoldersChip } from "./ContextFoldersChip";
import { LinkedSessionsChip } from "./LinkedSessionsChip";
import { TopBarFuncButton } from "./TopBarFuncButton";
import { ContextActivityButton } from "./ContextActivityButton";
import { SessionActivityIndicator } from "./SessionActivityIndicator";



/** Click-to-copy session uuid chip — same shape as the per-turn trace chip on
 * chat bubbles. The full id is what you grep the sidecar logs for
 * (`session=...`); we show a short prefix to keep the bar tidy. */
function SessionIdChip({ sessionId }: { sessionId?: string }) {
  const tr = useTranslations("shell");
  const [copied, setCopied] = useState(false);
  if (!sessionId) return null;
  const short = sessionId.slice(0, 8);
  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(sessionId);
          setCopied(true);
          setTimeout(() => setCopied(false), 1200);
        } catch {
          /* clipboard unavailable */
        }
      }}
      title={tr("topbar.idChipTitle", { id: sessionId })}
      className="min-h-ui-action shrink-0 whitespace-nowrap rounded border border-line2 px-1 py-px font-mono text-label text-muted transition-colors hover:border-violet/50 hover:text-txt [@media(pointer:coarse)]:min-h-ui-touch"
    >
      {copied ? tr("topbar.copied") : `#${short}`}
    </button>
  );
}

/** Dev 指纹徽标 + dev-swap 进度 hover 卡已迁往侧栏品牌行
 *  （components/devswap/DevBuildBadge / DevSwapCard，挂 SidebarHeader）。 */

export function TopBar({
  session,
  agent,
  running,
  waiting,
  compacting,
  usage,
  context,
  delegated,
}: {
  session: SessionMeta | null;
  agent: AgentConfig | null;
  running: boolean;
  waiting?: boolean;
  compacting?: boolean;
  usage?: SessionUsage | null;
  context?: ContextState | null;
  delegated?: ReactNode;
}) {
  const g = useGinno();
  const tr = useTranslations("shell");
  const [usageOpen, setUsageOpen] = useState(false);
  const hex = agentHex(agent?.color);



  return (
    // 标题栏单行基准 48px（新设计 2/5，docs/design/ui-style.md）：控件 32px + 上下 8px；
    // 内容换行或大字时按内容增高。
    <header data-session-topbar style={{ minHeight: "var(--ui-titlebar-h, 48px)" }} className="flex min-w-0 shrink-0 select-none flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-line px-4 py-1.5">
      <div className="flex min-w-[min(100%,12rem)] flex-1 flex-wrap items-center gap-x-2.5 gap-y-1">
        {/* 身份区(topbar-unification.md §2.4):agent 纯图标、标题左侧,名称进
            tooltip——侧栏行同款「图标+颜色」识别,让出的宽度全给标题。 */}
        {agent && (
          <span
            className="flex h-[18px] w-[18px] shrink-0 items-center justify-center"
            style={{ color: hex }}
            title={agent.name}
          >
            <AgentIcon name={agent.icon} className="h-[18px] w-[18px]" />
          </span>
        )}
        <h1 className="min-w-[5rem] max-w-full flex-1 truncate text-title font-semibold tracking-tight text-txt" title={session?.title || tr("topbar.newSession")}>
          {session?.title || tr("topbar.newSession")}
        </h1>
        <SessionIdChip sessionId={session?.id} />
        {/* 远端归属徽标（remote-session-design.md R3）：会话挂 remote_peer
            时紧跟标题区，一眼看出执行方在另一台机器。 */}
        {session?.remote_peer && (
          <RemotePeerBadge
            slug={session.remote_peer}
            resolvedName={session.remote_peer_name}
          />
        )}
      </div>

      {/* 功能按钮组(§2.3):五个同宽 32px,徽标 + hover 数据 + click 面板;
          home(无 session)整组隐藏(维持现状)。 */}
      {session && (
        <div className="flex min-w-0 max-w-full flex-wrap items-center gap-0.5">
          <span className="topbar-session-activity flex w-8 shrink-0 items-center justify-center">
            <SessionActivityIndicator activity={waiting ? "waiting" : compacting ? "compacting" : running ? "running" : "idle"} />
          </span>

          <GoalChip sessionId={session.id} />

          <ContextFoldersChip session={session} />

          <LinkedSessionsChip session={session} />

          {delegated}

          {/* ⭕ 上下文占用圆环：最近一次调用的 prompt / 模型窗口。 */}
          <ContextActivityButton key={session.id} sessionId={session.id} context={context} />

          {/* 📊 Stats:纯 hover 数据(决策点 D,会话累计口径)。数字走紧凑
              k/M/B（lib/format）——原始值动辄数十万 token，全数字在
              tooltip 里反而难读。 */}
          {usage && usage.calls > 0 && (
            <div className="relative">
              <TopBarFuncButton
                title={tr("topbar.usageTitle", {
                  input: fmtTokens(usage.input_tokens),
                  cache: fmtTokens(usage.cache_read_tokens),
                  output: fmtTokens(usage.output_tokens),
                  calls: usage.calls,
                })}
                onClick={() => setUsageOpen((v) => !v)}
                open={usageOpen}
              >
                <ArrowDownUp className="h-4 w-4" />
              </TopBarFuncButton>
              {usageOpen && (
                // 点击展开的分色明细卡（2026-11-11）：与 TurnMetaLine 胶囊
                // 同一视觉语言（↑蓝/↓绿/中性），缓存命中率只在这可见。
                <>
                  <div className="fixed inset-0 z-40" onClick={() => setUsageOpen(false)} />
                  <div className="absolute right-0 top-9 z-50 w-64 rounded-lg border border-line bg-card p-2.5 font-mono text-[11px] shadow-lg">
                    {(() => {
                      const hit = usage.input_tokens > 0
                        ? Math.round((usage.cache_read_tokens / usage.input_tokens) * 100)
                        : 0;
                      const row = "flex items-center justify-between py-0.5";
                      return (
                        <>
                          <div className="mb-1 text-[10px] uppercase tracking-wide text-faint">
                            {tr("topbar.usageHeading")}
                          </div>
                          <div className={row}>
                            <span className="text-sky-600 dark:text-sky-400">{tr("topbar.usageIn")}</span>
                            <span>{usage.input_tokens.toLocaleString()}</span>
                          </div>
                          <div className={row}>
                            <span className="text-sky-500/60">{tr("topbar.usageCache")}</span>
                            <span>
                              {usage.cache_read_tokens.toLocaleString()} · {hit}%
                            </span>
                          </div>
                          <div className={row}>
                            <span className="text-emerald-600 dark:text-emerald-400">{tr("topbar.usageOut")}</span>
                            <span>{usage.output_tokens.toLocaleString()}</span>
                          </div>
                          <div className={`${row} border-t border-line2/50 mt-1 pt-1`}>
                            <span className="text-muted">{tr("topbar.usageCalls")}</span>
                            <span>{usage.calls.toLocaleString()}</span>
                          </div>
                        </>
                      );
                    })()}
                  </div>
                </>
              )}
            </div>
          )}
        </div>
      )}

      <div className="ml-auto flex shrink-0 items-center gap-2">

      </div>
    </header>
  );
}
