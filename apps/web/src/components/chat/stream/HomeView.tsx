"use client";

// HomeView — 无会话时的落地页。

import { useEffect, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { landingGreeting } from "@/lib/utils";
import type { useGinno } from "@/lib/store";
import { FirstRunCards } from "../FirstRunCards";

export function HomeView({
  cover,
  agents,
  target,
  agentChips,
  composer,
  showFirstRun,
  firstRunBusy,
  onMountFolder,
  onAsk,
  onWorkflow,
  onDismiss,
  onChipFill,
  onOpenGoal,
  agentHome,
}: {
  cover?: ReactNode;
  agents: ReturnType<typeof useGinno>["agents"];
  target: string | null;
  agentChips: ReactNode;
  composer: ReactNode;
  showFirstRun: boolean;
  firstRunBusy: boolean;
  onMountFolder: () => void;
  onAsk: () => void;
  onWorkflow: () => void;
  onDismiss: () => void;
  onChipFill: (fill: string) => void;
  onOpenGoal?: () => void;
  /** 智能体首页（P02-04）：有值时替换通用问候区（职责 / 快捷任务 / 最近工作），
   *  composer 仍在下方——首页只是落地页的一种，首次发送前不建会话。 */
  agentHome?: ReactNode;
}) {
  const tc = useTranslations("chat");
  // Null on the first render so it matches the static export (see landingGreeting); the clock only
  // enters after mounting.
  const [hour, setHour] = useState<number | null>(null);
  useEffect(() => setHour(new Date().getHours()), []);
  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-4 pb-7 pt-5 sm:px-6">
      <div className="my-auto flex w-full flex-none flex-col items-center">
        {agentHome ? (
          <div className="w-full" data-agent-home-slot>
            {agentHome}
          </div>
        ) : (
          <>
            {cover}
            <div className="mt-4 text-center text-[26px] font-semibold tracking-tight text-txt">
              {landingGreeting(hour)}
            </div>
            <div className="mt-2 text-center text-[13px] text-faint">
              {tc("home.tagline")}
            </div>
          </>
        )}
        {showFirstRun && (
          <div className="mt-6 w-full max-w-[760px]">
            <FirstRunCards
              busy={firstRunBusy}
              onMountFolder={onMountFolder}
              onAsk={onAsk}
              onWorkflow={onWorkflow}
              onDismiss={onDismiss}
            />
          </div>
        )}
        <div key="composer-home" className="mt-5 w-full max-w-[760px]">
          <div className="mb-2 flex flex-wrap items-center gap-2">
            {agentChips}
            {!target && (
              <span className="ml-auto self-center text-[11px] text-faint">
                {tc("home.defaultAgentHint", { name: agents[0]?.name ?? tc("stream.fallbackAgent") })}
              </span>
            )}
          </div>
          {composer}
        </div>
        <div className="mt-6 flex max-w-[820px] flex-wrap justify-center gap-2.5">
          {[
            { icon: "📊", label: tc("home.chipExcelLabel"), fill: tc("home.chipExcelFill") },
            { icon: "🔁", label: tc("home.chipWorkflowLabel"), fill: tc("home.chipWorkflowFill") },
            { icon: "🧠", label: tc("home.chipMemoryLabel"), fill: tc("home.chipMemoryFill") },
          ].map((c) => (
            <button
              key={c.label}
              onClick={() => onChipFill(c.fill)}
              className="inline-flex items-center gap-2 rounded-full border border-line px-4 py-2 text-[12.5px] text-muted transition-colors hover:border-line2 hover:bg-card hover:text-txt"
            >
              <span>{c.icon}</span>
              {c.label}
            </button>
          ))}
          <button
            onClick={() => onOpenGoal?.()}
            className="inline-flex items-center gap-2 rounded-full border border-line px-4 py-2 text-[12.5px] text-muted transition-colors hover:border-line2 hover:bg-card hover:text-txt"
          >
            <span>🎯</span>
            {tc("home.setGoal")}
          </button>
        </div>
        <div className="mt-6 text-[11px] text-faint">
          {tc("home.hintLine")}
        </div>
      </div>
    </div>
  );
}
