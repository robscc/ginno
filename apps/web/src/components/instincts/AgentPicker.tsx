"use client";

import { useTranslations } from "next-intl";
import { UserRound } from "lucide-react";
import type { AgentConfig } from "@/lib/types";
import { AgentIcon } from "@/components/icons";

/** 本能管理对象选择器（P12）：`/instincts` 缺身份时先选人——不猜默认人、不展示全库。
 *  选人只回调宿主（宿主换 URL 查询参数，零会话 PATCH）。 */
export function AgentPicker({
  agents,
  loading,
  onPick,
}: {
  agents: AgentConfig[];
  loading: boolean;
  onPick: (id: string) => void;
}) {
  const t = useTranslations("instincts");
  return (
    <div
      className="mx-auto max-w-3xl px-4 py-6"
      data-testid="instincts-agent-picker"
      role="region"
      aria-label={t("pick.title")}
    >
      <h2 className="mb-4 flex items-center gap-2 text-base font-semibold">
        <UserRound className="h-4 w-4 text-violet" aria-hidden />
        {t("pick.title")}
      </h2>
      <p className="mb-4 text-xs leading-relaxed text-faint">{t("pick.description")}</p>
      {agents.length === 0 && !loading ? (
        <div className="rounded-lg border border-dashed border-line2 px-4 py-8 text-center text-xs text-faint">
          {t("pick.empty")}
        </div>
      ) : (
        <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {agents.map((a) => (
            <li key={a.id}>
              <button
                type="button"
                onClick={() => onPick(a.id)}
                data-testid={`instincts-pick-${a.id}`}
                className="flex min-h-11 w-full items-center gap-3 rounded-lg border border-line bg-card px-3 py-2.5 text-left transition-colors hover:border-violet/50 hover:bg-card2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
              >
                <AgentIcon name={a.icon} className="h-4 w-4 shrink-0 text-muted" aria-hidden />
                <span className="min-w-0">
                  <span className="block truncate text-[13px] text-txt">{a.name}</span>
                  <span className="block truncate font-mono text-[11px] text-faint">{a.id}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
