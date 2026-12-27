"use client";

// composerMenu — Composer 的 @ / slash 命令菜单（自 ChatStream.tsx 机械拆出，
// 行为逐字一致）：recomputeMenu 计算候选与高亮、pickItem 落选中项并把
// mention 写进输入框与 mentionsRef。远端会话 fail-closed 两道守卫原样保留。

import type { Dispatch, SetStateAction } from "react";
import type { useGinno } from "@/lib/store";
import type { SessionMeta, Team } from "@/lib/types";
import {
  applySelection,
  buildMenuItems,
  detectTrigger,
  firstEnabledIndex,
  mentionDisplayMap,
  mentionDisplayToken,
  type LinkedMentionEntry,
  type MenuItem,
  type ResolvedMention,
  type Trigger,
} from "@/components/chat/commandMenu";
import { isRemoteSession } from "@/components/chat/remoteGuard";

export type ComposerMenuState = { items: MenuItem[]; active: number; trigger: Trigger } | null;

export function createComposerMenu({
  g,
  session,
  plazaTeam,
  linkedMembers,
  menu,
  input,
  setInput,
  setMenu,
  textareaRef,
  mentionsRef,
  setTarget,
}: {
  g: ReturnType<typeof useGinno>;
  session: SessionMeta | null;
  plazaTeam?: Team;
  linkedMembers: LinkedMentionEntry[];
  menu: ComposerMenuState;
  input: string;
  setInput: Dispatch<SetStateAction<string>>;
  setMenu: Dispatch<SetStateAction<ComposerMenuState>>;
  textareaRef: { current: HTMLTextAreaElement | null };
  mentionsRef: { current: Record<string, ResolvedMention[]> };
  setTarget: Dispatch<SetStateAction<string | null>>;
}) {
  // ─── Command / mention autocomplete ────────────────────────────────────────
  // Re-evaluate whether the composer's current text+caret opens a menu. Called
  // on every input change and after programmatic edits (the "/" button).
  function recomputeMenu(text: string) {
    // 远端会话（审计 C2 fail-closed）：remote turn 只转发 user_text，
    // @mention / slash skill 到不了对端——菜单整体不弹（附件/slash 按钮
    // 已在 Composer 禁用，这里兜住键盘打 @ 与手打 "/" 的路径）。
    if (isRemoteSession(session)) {
      setMenu(null);
      return;
    }
    const caret = textareaRef.current?.selectionStart ?? text.length;
    const trigger = detectTrigger(text, caret);
    if (!trigger) {
      setMenu(null);
      return;
    }
    // artifact 菜单源 = 本会话条目在前 + 项目内其他会话条目（新会话也能
    // @ 到历史产物；去重按 id，选中走结构化 mention 精确解析）。
    const ownIds = new Set(g.artifacts.map((a) => a.id));
    const others = g.projectArtifacts.filter(
      (a) => !ownIds.has(a.id) && (!a.session_id || a.session_id !== session?.id),
    );
    // v1.3 话题：话题公共流主会话（type=team）也属于该团队——按 main 或 topics 命中。
    const team = session?.type === "team"
      ? plazaTeam ?? g.teams.find(
          (t) =>
            t.main_session_id === session.id ||
            (t.topics ?? []).some((tp) => tp.main_session_id === session.id),
        )
      : undefined;
    const teamMembers = session?.type === "team" ? team?.member_rows ?? [] : undefined;
    // @ 产物可见范围（独立空间）：团队主会话只见本团队产物——主会话 + 全部
    // 成员会话（含多会话）；无 session 归属的项目级产物保留。其他会话不变。
    const teamSessionIds = new Set<string>([
      team?.main_session_id ?? "",
      ...(team?.member_rows ?? []).flatMap((r) => r.session_ids?.length ? r.session_ids : [r.session_id]),
    ].filter(Boolean));
    const inTeamScope = (a: { session_id?: string | null }) =>
      !team || !a.session_id || teamSessionIds.has(a.session_id);
    const items = buildMenuItems(trigger, {
      skills: g.skills,
      agents: g.agents,
      // @session/@result 候选：LinkedSessionsChip 同款 members 投影
      // （linkedMembers state，见顶部 useEffect——打字路径零请求）。
      linkedSessions: linkedMembers,
      // @result 兜底候选（2026-11-05）：最近 20 个会话（引用任意历史会话的
      // 结论；@session 投递候选不受影响）。打字路径零请求——g.sessions 已在内存。
      recentSessions: [...(g.sessions ?? [])]
        .filter(
          (r) =>
            r.id !== (session?.id ?? null) &&
            (r.type ?? "") !== "subagent" &&
            !(r.type ?? "").startsWith("channel"),
        )
        .sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
        .slice(0, 20)
        .map((r) => ({ id: r.id, title: r.title, type: r.type, updated_at: r.updated })),
      artifacts: [...g.artifacts, ...others].filter(inTeamScope),
      sessionId: session?.id ?? null,
      teamMembers,
    });
    // P1-12：初始高亮落在首个**可选**项——blocked 成员排首位时，
    // active:0 会让高亮停在禁选项上，Enter 一击即中。
    const firstEnabled = firstEnabledIndex(items);
    setMenu(items.length ? { items, active: firstEnabled, trigger } : null);
  }

  // Insert the picked item, record its resolved mention, and refocus the caret
  // right after the inserted token (ready to type the prompt).
  function pickItem(item: MenuItem) {
    if (!menu) return;
    // P1-12：disabled（@ 投递的 blocked 成员）一律拒绝——鼠标侧已有守卫，
    // 但本函数也被键盘与程序化路径调用，入口再挡一次才是真禁选。
    if (item.disabled) return;
    // 远端会话（审计 C2）：recomputeMenu 已 fail-closed，菜单理论上开不了；
    // 这里再守一道（纵深防御，同 useModelPick 范式）——结构化 mention 在
    // remote turn 只会被当纯文本丢弃，不让它进输入框。
    if (isRemoteSession(session)) return;
    const caret = textareaRef.current?.selectionStart ?? input.length;
    const r = applySelection(input, caret, menu.trigger, item);
    let text = r.text;
    let newCaret = r.caret;
    // 显示形态化（2026-11-10 用户定稿）：mention 选中后输入框里插
    // 「emoji + 名」而非裸 `@kind:label` token（协议 token 经
    // mentionDisplayMap 在发送时还原，runtime 语义零改动）。
    if (r.mention) {
      const token = `@${r.mention.kind}:${r.mention.label} `;
      const display = mentionDisplayToken(r.mention.kind, r.mention.label);
      if (text.includes(token)) {
        text = text.replace(token, display);
        newCaret = r.caret - token.length + display.length;
        mentionDisplayMap.set(display, token);
      }
    }
    setInput(text);
    setMenu(null);
    if (r.mention && session) {
      const sid = session.id;
      const rest = (mentionsRef.current[sid] ?? []).filter(
        (m) => !(m.kind === r.mention!.kind && m.id === r.mention!.id),
      );
      mentionsRef.current[sid] = [...rest, r.mention];
    }
    // @agent also retargets the turn — same code path as the "Ask X" chips, so
    // the structured mention and agent_id never disagree from the UI.
    if (item.kind === "agent") setTarget(item.id);
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(r.caret, r.caret);
      }
    });
  }

  return { recomputeMenu, pickItem };
}
