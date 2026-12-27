// 自 TeamShell.tsx 拆出的团队空间动作集合（引导卡关闭 / 汇总条收起持久化 /
// 团队 uuid 复制 / 一句话建队回执 / 团队改名·归档·解散）。纯函数工厂：状态仍
// 由 TeamShell 的 useState 持有，这里只负责读写与调 runtime API，行为未改。
import { t } from "@/i18n/provider";
import * as api from "@/lib/runtime";
import type { Team } from "@/lib/types";
import type { TeamCreateMeta } from "./TeamFromPromptModal";
import type { TeamView } from "./useTeamMemberNavigation";

/** P2-4 新建团队引导卡的「已读」标记（按团队 id 持久化）。 */
export const GUIDE_DISMISS_KEY = (teamId: string) => `ginno-team-guide-dismissed:${teamId}`;
/** P2-15 未读汇总条：收起状态按团队持久化。 */
export const DIGEST_COLLAPSE_KEY = (teamId: string) => `ginno-team-digest-collapsed:${teamId}`;

/** next-intl 的 chat 域翻译函数（与 TeamShell 的 useTranslations("chat") 同型）。 */
type ChatTc = ReturnType<typeof useTranslations<"chat">>;
import { useTranslations } from "next-intl";

export interface TeamShellActionDeps {
  tc: ChatTc;
  teamId: string | null;
  setTeamId: (id: string | null) => void;
  setView: (v: TeamView) => void;
  refresh: () => Promise<Team[]>;
  afterMutate: () => Promise<void>;
  reloadSessions: () => void | Promise<void>;
  renamingId: string | null;
  renameText: string;
  setRenamingId: (v: string | null) => void;
  setConfirmDisbandId: (v: string | null) => void;
  setMenuId: (v: string | null) => void;
  setNotice: (v: string | null) => void;
  setGuideDismissed: (updater: (prev: Record<string, boolean>) => Record<string, boolean>) => void;
  setDigestCollapsed: (updater: (prev: Record<string, boolean>) => Record<string, boolean>) => void;
  setIdCopied: (v: boolean) => void;
  setPromptOpen: (v: boolean) => void;
  setCreateNotice: (v: TeamCreateMeta | null) => void;
}

export function createTeamShellActions(deps: TeamShellActionDeps) {
  const {
    tc,
    teamId,
    setTeamId,
    setView,
    refresh,
    afterMutate,
    reloadSessions,
    renamingId,
    renameText,
    setRenamingId,
    setConfirmDisbandId,
    setMenuId,
    setNotice,
    setGuideDismissed,
    setDigestCollapsed,
    setIdCopied,
    setPromptOpen,
    setCreateNotice,
  } = deps;

  const dismissGuide = (id: string) => {
    setGuideDismissed((prev) => ({ ...prev, [id]: true }));
    try {
      localStorage.setItem(GUIDE_DISMISS_KEY(id), "1");
    } catch {
      /* 存储不可用——本次会话内仍然生效 */
    }
  };

  const setDigestOpenFor = (id: string, open: boolean) => {
    setDigestCollapsed((prev) => ({ ...prev, [id]: !open }));
    try {
      localStorage.setItem(DIGEST_COLLAPSE_KEY(id), open ? "0" : "1");
    } catch {
      /* 存储不可用——本次会话内仍然生效 */
    }
  };

  const copyTeamId = async (id: string) => {
    try {
      await navigator.clipboard.writeText(id);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = id;
      ta.style.cssText = "position:fixed;opacity:0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    setIdCopied(true);
    setTimeout(() => setIdCopied(false), 1200);
  };

  // P2-2：一句话建队成功后——关弹窗、刷新列表、选中新团队、留下回执。
  // 后端通常直接回 team；若旧 runtime 没带，就按名称从刷新后的列表里找。
  const handlePromptCreated = async (created: Team | null, meta: TeamCreateMeta) => {
    setPromptOpen(false);
    const list = await refresh();
    void reloadSessions();
    const picked = created ?? list.find((t) => !t.archived && t.name === meta.name) ?? null;
    if (picked) setTeamId(picked.id);
    setView({ kind: "main" });
    setCreateNotice(meta);
  };

  // ---- 团队管理动作 ----
  const patchTeamLocal = async (id: string, patch: Record<string, unknown>) => {
    // P2-18：rename/archive 失败不再裸奔——ok:false 与异常都可见。
    try {
      const r = await api.patchTeam(id, patch);
      if (!r.ok) {
        setNotice(r.error || tc("team.patchFailed"));
        return;
      }
      await refresh();
    } catch {
      setNotice(tc("team.patchFailed"));
    }
  };

  const submitRename = async () => {
    const id = renamingId;
    const name = renameText.trim();
    setRenamingId(null);
    if (id && name) await patchTeamLocal(id, { name });
  };

  const disband = async (id: string, force = false) => {
    setConfirmDisbandId(null);
    setMenuId(null);
    try {
      const r = await api.deleteTeam(id, force);
      if (!r.ok) {
        // P1-16：防呆回执改用内联错误条——alert() 在 Tauri webview 不可靠
        // （ConfirmModal docstring 的仓库纪律）。点名正在运行的成员。
        setNotice(
          r.live?.length && !force
            ? tc("team.disbandBlocked", { names: r.live.join(t(", ", "、")) })
            : r.error || tc("team.disbandFailed"),
        );
        return;
      }
    } catch {
      setNotice(tc("team.disbandFailed"));
      return;
    }
    if (teamId === id) setTeamId(null);
    await afterMutate();
  };

  return {
    dismissGuide,
    setDigestOpenFor,
    copyTeamId,
    handlePromptCreated,
    patchTeamLocal,
    submitRename,
    disband,
  };
}
