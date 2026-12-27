"use client";

// 自 TeamShell.tsx 拆出的四条内联横幅：操作失败提示 / 离线重连 / 主会话缺失 /
// 一句话建队回执。纯展示组件，关闭与重试回调仍由 TeamShell 提供。
import { WifiOff, X } from "lucide-react";
import { useTranslations } from "next-intl";
import type { TeamCreateMeta } from "./TeamFromPromptModal";

export interface TeamShellBannersProps {
  notice: string | null;
  onDismissNotice: () => void;
  offline: boolean;
  onRetry: () => void;
  mainMissing: boolean;
  createNotice: TeamCreateMeta | null;
  onDismissCreateNotice: () => void;
}

export function TeamShellBanners({
  notice,
  onDismissNotice,
  offline,
  onRetry,
  mainMissing,
  createNotice,
  onDismissCreateNotice,
}: TeamShellBannersProps) {
  const tc = useTranslations("chat");

  return (
    <>
    {/* P2-18：操作失败的内联错误条（替代 alert，可手动关闭）。 */}
    {notice && (
      <div className="mx-4 mt-2 flex items-start gap-2 rounded-lg border border-red/40 bg-red/10 px-3 py-2 text-xs text-red">
        <span className="min-w-0 flex-1 leading-relaxed">{notice}</span>
        <button
          onClick={() => onDismissNotice()}
          className="shrink-0 transition-opacity hover:opacity-70"
          title={tc("team.guideDismiss")}
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    )}

    {/* P2-18/P1-11：离线横幅——WS 断开或拉取失败时明示「正在重连」，
        数据是缓存；自动重连之外给一个手动重试。 */}
    {offline && (
      <div className="mx-4 mt-2 flex items-center gap-2 rounded-lg border border-yellow-500/40 bg-yellow-500/10 px-3 py-1.5 text-[11px] text-yellow-500">
        <WifiOff className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0 flex-1">{tc("team.offlineBanner")}</span>
        <button
          onClick={() => onRetry()}
          className="shrink-0 rounded border border-yellow-500/40 px-2 py-0.5 transition-colors hover:bg-yellow-500/10"
        >
          {tc("team.retry")}
        </button>
      </div>
    )}

    {/* P2-1：主会话被删 → 团队协作不可用。横幅常驻在顶栏下方，三个视图
        都能看到；不静默打开一个空会话。 */}
    {mainMissing && (
      <div className="mx-4 mt-2 rounded-lg border border-red/40 bg-red/10 px-3 py-2 text-xs leading-relaxed text-red">
        <div className="font-medium">{tc("team.mainMissingBanner")}</div>
        <div className="mt-0.5 text-[11px] text-red/80">
          {tc("team.mainMissingHint")}
        </div>
      </div>
    )}

    {/* P2-2 创建回执：成员失败与首个任务是否投递都是可行动信息，不静默
        吞掉；可手动关闭。 */}
    {createNotice && (
      <div className="mx-4 mt-2 flex items-start gap-2 rounded-lg border border-green/30 bg-green/5 px-3 py-2 text-xs">
        <div className="min-w-0 flex-1 space-y-0.5">
          <div className="font-medium text-green">
            {tc("team.promptCreatedNotice", { name: createNotice.name })}
          </div>
          {createNotice.memberErrors.length > 0 && (
            <div className="text-yellow">
              {tc("team.promptMemberErrors", { errors: createNotice.memberErrors.join("; ") })}
            </div>
          )}
          {createNotice.firstTaskRequested && (
            <div className={createNotice.firstTaskDelivered ? "text-muted" : "text-yellow"}>
              {tc(
                createNotice.firstTaskDelivered
                  ? "team.promptFirstTaskDelivered"
                  : "team.promptFirstTaskNotDelivered",
              )}
            </div>
          )}
        </div>
        <button
          onClick={() => onDismissCreateNotice()}
          className="shrink-0 text-[11px] text-faint transition-colors hover:text-muted"
        >
          {tc("team.guideDismiss")}
        </button>
      </div>
    )}
    </>
  );
}
