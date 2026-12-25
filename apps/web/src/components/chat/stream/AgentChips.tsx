"use client";

// AgentChips — composer 上方的 @agent 选择 chips（自 ChatStream.tsx 机械拆出，
// 渲染逐字一致）。「推荐」标签由草稿关键词派生（render 期，同 sel 模式）。

import { useTranslations } from "next-intl";
import { agentHex } from "@/lib/theme";
import { AgentIcon, Icon } from "@/components/icons";
import type { useGinno } from "@/lib/store";
import type { SessionMeta } from "@/lib/types";
import { useA2aPeers } from "@/lib/useA2aPeers";
import { useLocale } from "next-intl";
import { recommendAgentId } from "../streamCore";
import { peerEndpointHint, peerTargetValue } from "./peerTarget";

export function AgentChips({
  g,
  session,
  target,
  input,
  onSelect,
  onDeliver,
}: {
  g: ReturnType<typeof useGinno>;
  session: SessionMeta | null;
  target: string | null;
  input: string;
  onSelect: (id: string | null) => void;
  /** 团队广场专用：点 chip = 插入 @mention 投递，而不是换 persona（P1-20）。 */
  onDeliver?: (agentId: string) => void;
}) {
  const tc = useTranslations("chat");
  const recAgentId = recommendAgentId(input, new Set(g.agents.map((a) => a.id)), useLocale().startsWith("zh"));
  // 远端 peer 候选（remote-session-design.md R3 定案 #10）：只在首页拉取
  // ——peer 是「新建对话的执行方」，会话建立后归属已定（定案 #11 不可中途
  // 切换），会话内不需要这份列表。
  const peers = useA2aPeers(!session);

  // P1-20：团队广场的语义是**投递给成员**，不是「Ask X」换 persona。
  // 此前渲染全量 agent + persona 文案，选到非成员会静默失败（deliver 解析
  // 不到该 agent 的成员实例）。改为只列本团队成员，blocked 禁选。
  const team = session?.type === "team"
    ? g.teams.find((t) => t.main_session_id === session.id)
    : undefined;
  if (team) {
    const rows = team.member_rows ?? [];
    if (!rows.length) return null;
    return (
      <>
        {rows.map((r) => {
          const a = g.agents.find((x) => x.id === r.agent_id);
          const hex = agentHex(a?.color);
          const blocked = r.status === "blocked";
          return (
            <button
              key={r.instance_id}
              disabled={blocked}
              title={blocked ? tc("team.chipBlocked") : tc("team.chipDeliverTitle")}
              onClick={() => !blocked && onDeliver?.(r.agent_id)}
              className={
                blocked
                  ? "flex cursor-not-allowed items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted opacity-40"
                  : "flex items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted transition-colors hover:border-line2 hover:text-txt"
              }
            >
              <AgentIcon name={a?.icon ?? "bot"} className="h-3.5 w-3.5" style={{ color: hex }} />
              {tc("team.chipDeliver", { name: r.display_name })}
              {blocked && <span className="text-[10px]">⛔</span>}
            </button>
          );
        })}
      </>
    );
  }

  // 远端会话（定案 #11）：执行方已钉死在远端节点，本地 agent 切换 chips
  // 整行隐藏——留着只会诱导「切了等于换会话」的非法操作。
  if (session?.remote_peer) return null;

  // 个人会话身份固定（agent 方案 P03-01）：会话内不渲染选择器，只读展示绑定
  // 身份——没有「切换 / 邀请 / 移交」动作。换人只能在其名下独立新建。
  if (session) {
    const bound = g.agents.find((a) => a.id === session.agent_id) ?? null;
    // 只读身份（v1.3 P03）：升级前没有身份的旧会话 / 绑定角色已删除——不显示
    // 选择器，也不冒充别的角色，只说明现状。
    if (session.agent_readonly || !bound) {
      const unbound = !session.agent_id || session.agent_readonly === "SESSION_AGENT_UNBOUND";
      return (
        <span
          data-testid={session.agent_readonly ? "composer-agent-readonly-badge" : undefined}
          title={tc(unbound ? "agentChips.unboundTitle" : "agentChips.unavailableTitle", { id: session.agent_id ?? "" })}
          className="flex items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted"
        >
          {tc(unbound ? "agentChips.unbound" : "agentChips.unavailable", { id: session.agent_id ?? "" })}
        </span>
      );
    }
    return (
      <span
        data-testid="composer-bound-agent"
        title={tc("agentChips.boundTitle", { name: bound.name })}
        className="flex items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted"
      >
        <AgentIcon name={bound.icon} className="h-3.5 w-3.5" style={{ color: agentHex(bound.color) }} />
        {tc("agentChips.bound", { name: bound.name })}
      </span>
    );
  }

  return (
    <>
      {g.agents.map((a) => {
        const sel = target === a.id;
        const hex = agentHex(a.color);
        const rec = recAgentId === a.id && !sel;
        return (
          <button
            key={a.id}
            type="button"
            aria-pressed={sel}
            data-agent-chip={a.id}
            onClick={() => onSelect(sel ? null : a.id)}
            className={
              sel
                ? "flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs transition-colors"
                : "flex items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted transition-colors hover:border-line2 hover:text-txt"
            }
            style={sel ? { borderColor: hex, background: hex + "1a", color: hex } : undefined}
          >
            <AgentIcon name={a.icon} className="h-3.5 w-3.5" style={{ color: hex }} />
            {tc("agentChips.ask", { name: a.name })}
            {rec && (
              <span className="rounded-full border border-yellow/40 bg-yellow/10 px-1.5 text-[10px] leading-4 text-yellow">
                {tc("agentChips.recommended")}
              </span>
            )}
          </button>
        );
      })}
      {/* 远端 peer 与本地 agent 并列（定案 #10）：机器图标 + 地址提示，
          一眼看出「这轮在哪台机器跑」。仅首页（!session）——选中后随
          createAndSend 以 remote_peer 建会话；target 用 peer:<slug> 前缀
          与本地 agent id 区分（peerTarget.ts）。 */}
      {!session &&
        peers
          .filter((p) => p.enabled)
          .map((p) => {
            const val = peerTargetValue(p.slug);
            const sel = target === val;
            return (
              <button
                key={p.slug}
                data-testid={`remote-peer-chip-${p.slug}`}
                onClick={() => onSelect(sel ? null : val)}
                title={tc("remote-peer-chip-title", { name: p.name, endpoint: p.endpoint })}
                className={
                  sel
                    ? "flex items-center gap-1.5 rounded-lg border border-violet/60 bg-violet/10 px-2.5 py-1 text-xs text-violet transition-colors"
                    : "flex items-center gap-1.5 rounded-lg border border-line bg-card px-2.5 py-1 text-xs text-muted transition-colors hover:border-line2 hover:text-txt"
                }
              >
                <Icon name="server" className="h-3.5 w-3.5" />
                {tc("remote-peer-chip-ask", { name: p.name })}
                <span className="max-w-[14rem] truncate font-mono text-[10px] text-faint">
                  {peerEndpointHint(p.endpoint)}
                </span>
              </button>
            );
          })}
    </>
  );
}
