import { filterByText } from "@/lib/sessionTextFilter";
import { hiddenSessionIds } from "@/lib/sessionVisibility";
import type { SessionMeta } from "@/lib/types";

// 在原始树上判定隐藏关系，避免只命中子标题时把隐藏子树当成孤儿展示。
export function sidebarMatches(sessions: SessionMeta[], query: string) {
  if (!query) return { sessions, total: null };
  const hidden = hiddenSessionIds(sessions);
  const eligible = hidden.size ? sessions.filter((s) => !hidden.has(s.id)) : sessions;
  return {
    sessions: filterByText(eligible, query, (s) => s.title || ""),
    total: eligible.length,
  };
}

export function sidebarEmptyState(total: number, hasQuery: boolean, agent: string | null) {
  if (!total || (!hasQuery && !agent)) return "noSessions";
  if (agent) return hasQuery ? "combined" : "agent";
  return "keyword";
}

const graphemes = typeof Intl.Segmenter === "function" ? new Intl.Segmenter() : null;

/** 只切一次，实际省略由 CSS 随可用宽度决定。英文保留更长的词尾。 */
export function splitSidebarTitle(title: string) {
  title = title.replace(/\s+/g, " ").trim();
  const keep = /[\x20-\x7e]{7}$/.test(title) ? 7 : 3;
  if (title.length <= keep + 1) return null;
  let start = title.length - keep;
  if (/[^\x20-\x7e\u4e00-\u9fff]/.test(title.slice(start - 1))) {
    if (!graphemes) return null;
    start = graphemes.segment(title).containing(start)?.index ?? 0;
  }
  return start ? [title.slice(0, start), title.slice(start)] as const : null;
}
