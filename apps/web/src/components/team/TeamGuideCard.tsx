"use client";

// 自 TeamShell.tsx 拆出的新建团队引导卡（P2-4）：空会话里提示下一步做什么。
// 显示条件（成员为空或团队创建不足 1 天、且未被关掉）由 TeamShell 判定后传入。
import { useTranslations } from "next-intl";

export interface TeamGuideCardProps {
  teamName: string;
  onDismiss: () => void;
}

export function TeamGuideCard({ teamName, onDismiss }: TeamGuideCardProps) {
  const tc = useTranslations("chat");

  return (
    <div className="mx-4 mt-2 flex items-start gap-2 rounded-lg border border-violet/30 bg-violet/5 px-3 py-2 text-xs">
      <span className="min-w-0 flex-1 leading-relaxed text-muted">
        {tc("team.guideCard", { name: teamName })}
      </span>
      <button
        onClick={() => onDismiss()}
        className="shrink-0 text-[11px] text-faint transition-colors hover:text-muted"
      >
        {tc("team.guideDismiss")}
      </button>
    </div>
  );
}
