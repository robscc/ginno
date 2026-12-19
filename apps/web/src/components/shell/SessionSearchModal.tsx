"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { SearchMessageHit } from "@/lib/runtime";
import type { SessionMeta } from "@/lib/types";
import {
  SEARCH_SCOPES,
  isOrphan,
  partitionBySource,
  scopeHiddenIds,
  sessionSource,
  sessionSourceText,
  shortSessionId,
  type SearchGroups,
  type SearchScope,
} from "@/lib/searchScope";
import { stashOpenMemberIntent } from "@/components/team/openMemberIntent";
import { parseLabelQuery, sessionMatchesLabel } from "@/lib/sessionTags";
import {
  MessageHitRow,
  SessionHitRow,
} from "@/components/shell/searchShared";

/** ⌘K search (V2 P0-1): non-empty queries hit the unified /api/search
 *  endpoint (200ms debounce) and render TWO groups — session-title hits and
 *  message-content snippets. An empty query keeps the local recent list, and
 *  endpoint failure falls back to the old in-memory title ∪ agent-name filter.
 *  ↑↓/Enter/click opens the session; a message hit also anchors its row in the
 *  transcript (see TranscriptList). */
const MESSAGE_ROWS = 8;

type SearchAll = {
  sessions: SessionMeta[];
  messages: SearchMessageHit[];
  indexed: number;
  indexing: boolean;
};

type Hit = { kind: "session"; session: SessionMeta } | { kind: "message"; hit: SearchMessageHit };

/** 上一次从搜索里打开的结果（P01-03：返回再打开时焦点落回原结果）。 */
export interface SearchMemory {
  q: string;
  scope: SearchScope;
  key: string;
}

function hitKey(item: Hit): string {
  return item.kind === "session" ? item.session.id : `${item.hit.session_id}:${item.hit.message_id}`;
}

export function SessionSearchModal({
  onClose,
  onOpen,
  memory = null,
  onRemember,
}: {
  onClose: () => void;
  onOpen: (sessionId: string, messageId?: string) => void;
  /** 上次打开的结果；重新打开时恢复关键词、范围与焦点行。 */
  memory?: SearchMemory | null;
  /** 打开结果时记下、直接关闭时清空（AppShell 持有，不落存储）。 */
  onRemember?: (m: SearchMemory | null) => void;
}) {
  const g = useGinno();
  const router = useRouter();
  const tr = useTranslations("shell");
  const [q, setQ] = useState(memory?.q ?? "");
  // 搜索范围（P01-03）：默认「个人」，与侧栏同一可见性；跨空间需显式切换。
  const [scope, setScope] = useState<SearchScope>(memory?.scope ?? "personal");
  const restoredFocus = useRef(false);
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  // 服务端统一搜索结果；null = 没有可用结果（空查询/请求中/失败）。
  const [server, setServer] = useState<SearchAll | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [showAllMessages, setShowAllMessages] = useState(false);
  const needle = q.trim();

  // 非空查询走防抖 200ms 的统一搜索；每次查询变化先清掉上一轮结果，避免在
  // 防抖窗内按 Enter 打开一个已经不属于当前关键词的会话。
  // #label 前缀（label-icon-design §4）：前端按 label 过滤（子串、忽略大
  // 小写、命中任一 label），不打服务端——labels 本来就在列表数据里。
  const { isLabel: isLabelQuery, label: labelNeedle } = useMemo(
    () => parseLabelQuery(needle),
    [needle],
  );

  useEffect(() => {
    if (!needle || isLabelQuery) {
      setServer(null);
      setLoading(false);
      setFailed(false);
      return;
    }
    let alive = true;
    setServer(null);
    setLoading(true);
    const timer = setTimeout(async () => {
      try {
        const r = await api.searchAll(needle, { limit: 20 });
        if (!alive) return;
        setServer({
          sessions: r.sessions ?? [],
          messages: r.messages ?? [],
          indexed: r.index?.indexed ?? 0,
          indexing: !!r.index?.indexing,
        });
        setFailed(false);
      } catch {
        if (!alive) return;
        setFailed(true); // 端点不可用 → 退回本地过滤（见 titleHits）
      } finally {
        if (alive) setLoading(false);
      }
    }, 200);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [needle, isLabelQuery]);

  // 影子/团队空间会话整类不进搜索（scheduled-tasks-design §3.6/§10 决议 5），
  // 其子树（定时任务拉起的 subagent 等）随父级一并排除（sessionVisibility）。
  const hidden = useMemo(() => scopeHiddenIds(g.sessions, scope), [g.sessions, scope]);

  // 空查询的「最近会话」列表按 P1-1 的归档语义收口：archived 且 7 天无活动
  // 的不再占位；但搜索本身仍能命中它们（归档 = 藏起来，不是丢掉）。
  const recent = useMemo(() => {
    const now = Math.floor(Date.now() / 1000);
    return [...g.sessions]
      .filter((s) => !hidden.has(s.id))
      .sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
      .filter((s) => !(s.archived === true && now - (s.updated ?? 0) > 7 * 86400));
  }, [g.sessions, hidden]);

  // 非空查询的标题命中：服务端 /api/search 的 sessions；失败时退回本地
  // 标题 ∪ Agent 名过滤（C+ 方案⑤，与旧行为一致）。
  const titleHits = useMemo<SessionMeta[]>(() => {
    if (!needle) return [];
    // # 前缀：按 label 本地过滤（# 后整串当作 label，混合语法 MVP 不支持）
    if (isLabelQuery) {
      return [...g.sessions]
        .filter((s) => !hidden.has(s.id) && sessionMatchesLabel(s.labels, labelNeedle))
        .sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0));
    }
    if (server) return server.sessions.filter((s) => !hidden.has(s.id));
    if (!failed) return []; // 首次请求在飞
    const agentName = (s: SessionMeta) =>
      (g.agents.find((a) => a.id === s.agent_id)?.name || "").toLowerCase();
    const ql = needle.toLowerCase();
    return [...g.sessions]
      .filter((s) => !hidden.has(s.id))
      .sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
      .filter(
        (s) =>
          (s.title || "").toLowerCase().includes(ql) || agentName(s).includes(ql),
      );
  }, [needle, isLabelQuery, labelNeedle, server, failed, hidden, g.sessions, g.agents]);

  const messageHits = useMemo<SearchMessageHit[]>(
    () => (server ? server.messages.filter((m) => !hidden.has(m.session_id)) : []),
    [server, hidden],
  );
  const visibleMessages = showAllMessages ? messageHits : messageHits.slice(0, MESSAGE_ROWS);

  const items = useMemo<Hit[]>(() => {
    if (!needle) return recent.map((session) => ({ kind: "session", session }));
    return [
      ...titleHits.map((session): Hit => ({ kind: "session", session })),
      ...visibleMessages.map((hit): Hit => ({ kind: "message", hit })),
    ];
  }, [needle, recent, titleHits, visibleMessages]);

  // 同名结果按来源分组（P01-03）：个人 / 远端 / 团队；孤儿落在个人组、只出现一次。
  const groups = useMemo<SearchGroups>(() => {
    const flat = needle ? titleHits : recent;
    return partitionBySource(flat);
  }, [needle, titleHits, recent]);
  const grouped = scope === "all" && (
    groups.remote.length > 0 || groups.team.length > 0 || groups.personal.length > 1
  );
  const orderedSessions = grouped
    ? [...groups.personal, ...groups.remote, ...groups.team]
    : (needle ? titleHits : recent);
  const firstIndexOf = (sid: string) =>
    items.findIndex((it) => it.kind === "session" && it.session.id === sid);

  const rowMeta = (session: SessionMeta) => {
    if (scope !== "all") return undefined;
    const src = sessionSourceText(session, g.agents, g.teams);
    const spaceLabel = tr(`search.spaces.${src.space}`);
    return (
      <span className="flex min-w-0 max-w-[45%] shrink-0 items-center gap-1 text-[10px] text-faint">
        <span
            data-search-space={src.space}
            className="shrink-0 rounded border border-line2 px-1 leading-4"
          >
          {spaceLabel}
        </span>
        {src.who && <span className="truncate">{src.who}</span>}
        <span className="shrink-0 tabular-nums">{shortSessionId(session.id)}</span>
      </span>
    );
  };

  // P10-01：记下打开弹窗前的焦点（侧栏「搜索会话」按钮 / ⌘K 时的输入框）。直接关闭
  // （Esc、点遮罩）时焦点回到它；选中结果跳转会话时不回——那时触发项可能已随面板收起。
  // 只在卸载且弹窗确已离开 DOM 时恢复（StrictMode 的模拟卸载不抢输入框焦点），且触发项
  // 仍可见才聚焦，隐藏元素不抢焦点（qa-shell D2）。
  const originRef = useRef<HTMLElement | null>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const restoreOriginOnClose = useRef(true);
  useEffect(() => {
    originRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current; // 本次挂载的弹窗节点：卸载后用它判断弹窗确已离开 DOM
    return () => {
      const origin = originRef.current;
      requestAnimationFrame(() => {
        if (!restoreOriginOnClose.current || !origin) return;
        if (dialog && dialog.isConnected) return;
        if (origin.isConnected && origin.getClientRects().length > 0) {
          origin.focus({ preventScroll: true });
        }
      });
    };
  }, []);
  useEffect(() => {
    inputRef.current?.focus();
  }, []);
  useEffect(() => {
    // 恢复上次打开的结果时不要重置高亮行（下面的焦点恢复 effect 接管）。
    if (restoredFocus.current) setActive(0);
    setShowAllMessages(false);
  }, [q, server]);
  // P01-03：返回后再打开，焦点落在原结果行。等关键词的结果落定再定位，
  // 首次结果（server 为 null 且未失败）不算。
  useEffect(() => {
    if (!memory || restoredFocus.current) return;
    // 关键词的服务端结果落定后再定位（首帧 server 为 null 且未失败 = 请求在飞）。
    if (needle && !server && !failed && !isLabelQuery) return;
    restoredFocus.current = true;
    const i = items.findIndex((it) => hitKey(it) === memory.key);
    setActive((a) => (i >= 0 ? i : a));
    requestAnimationFrame(() => {
      const el = document.querySelector('[data-search-hit="true"]');
      if (el instanceof HTMLElement) el.focus();
    });
  }, [items, server, failed, isLabelQuery, needle, memory]);
  // 结果集变短（关键词变化/收起更多）时把高亮行夹回范围内。
  useEffect(() => {
    setActive((a) => Math.min(a, Math.max(0, items.length - 1)));
  }, [items.length]);

  const closePlain = () => {
    onRemember?.(null);
    onClose();
  };
  /** 打开一条会话：个人 / 远端 / 孤儿 → 主窗口会话；团队主会话 → 团队话题；
   *  团队成员 → 成员工作台（复用既有的一次性跳转意图，/team 挂载时消费）。 */
  const openSid = (sid: string, messageId?: string) => {
    const target = g.sessions.find((x) => x.id === sid);
    if (target && sessionSource(target) === "team") {
      const team = (g.teams).find(
        (t) => t.main_session_id === sid || t.members.some((m) => m.session_id === sid),
      );
      const member = team?.members.find((m) => m.session_id === sid);
      if (team && (member || target.type === "team")) {
        stashOpenMemberIntent({
          teamId: team.id,
          instanceId: member?.instance_id ?? "",
          sessionId: sid,
          ...(member ? {} : { view: "main" as const }),
        });
        router.push("/team");
        return;
      }
    }
    onOpen(sid, messageId);
  };
  const remember = (item: Hit) => onRemember?.({ q: needle, scope, key: hitKey(item) });
  // 选中结果 = 跳到目标会话，焦点交给目标页，不回触发项。
  const leaveFor = (item: Hit) => {
    restoreOriginOnClose.current = false;
    remember(item);
  };
  const pickSession = (sid: string, item: Hit) => {
    leaveFor(item);
    openSid(sid);
    onClose();
  };
  const pickMessage = (hit: SearchMessageHit, item: Hit) => {
    leaveFor(item);
    openSid(hit.session_id, hit.message_id);
    onClose();
  };
  const pickItem = (item: Hit | undefined) => {
    if (!item) return;
    if (item.kind === "session") pickSession(item.session.id, item);
    else pickMessage(item.hit, item);
  };

  // 只在请求落定（成功或已退回本地）后显示「无结果」，避免首帧闪空态。
  // 索引仍在建立时不算「无结果」——消息片段可能稍后出现，标题命中照常展示。
  const noHits =
    !!needle &&
    !loading &&
    (!!server || failed || isLabelQuery) &&
    !server?.indexing &&
    titleHits.length === 0 &&
    messageHits.length === 0;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 pt-[12vh]"
      onClick={closePlain}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-label={tr("search.dialogLabel")}
        className="w-[560px] max-w-[90vw] overflow-hidden rounded-xl border border-line bg-card shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 border-b border-line px-3">
          <Search className="h-4 w-4 shrink-0 text-faint" />
          <input
            ref={inputRef}
            value={q}
            onChange={(e) => { setQ(e.target.value); restoredFocus.current = true; }}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                closePlain();
                return;
              }
              onNavKey(e);
            }}
            placeholder={tr("search.placeholder")}
            className="w-full bg-transparent py-3 text-sm text-txt outline-none placeholder:text-faint"
          />
        </div>
        {/* 范围切换（P01-03）：默认个人；跨空间需显式选择。 */}
        <div
          role="radiogroup"
          aria-label={tr("search.scopeLabel")}
          className="flex items-center gap-1 border-b border-line px-3 py-1.5"
        >
          {SEARCH_SCOPES.map((key) => (
            <button
              key={key}
              type="button"
              role="radio"
              aria-checked={scope === key}
              data-search-scope={key}
              onClick={() => { setScope(key); restoredFocus.current = true; }}
              className={`rounded-md border px-2 py-0.5 text-[11px] transition-colors ${
                scope === key
                  ? "border-violet/50 bg-violet/10 text-txt"
                  : "border-line text-muted hover:text-txt"
              }`}
            >
              {tr(`search.scopes.${key}`)}
            </button>
          ))}
        </div>
        <div className="max-h-[46vh] overflow-y-auto py-1" onKeyDown={onNavKey}>
          {loading && (
            <div className="px-3 py-6 text-center text-xs text-faint">{tr("search.loading")}</div>
          )}
          {noHits && (
            <div className="px-3 py-6 text-center text-xs text-faint">{tr("search.empty")}</div>
          )}

          {renderSessionRows()}

          {needle && !loading && !noHits && (
            <>
              <div className="px-3 pb-0.5 pt-2 text-[10px] font-medium text-faint">
                {tr("search.sections.messages")}
              </div>
              {visibleMessages.map((hit, i) => {
                const flatIndex = orderedSessions.length + i;
                return (
                  <MessageHitRow
                    key={`${hit.session_id}:${hit.message_id}:${i}`}
                    hit={hit}
                    needle={needle}
                    active={flatIndex === active}
                    onMouseEnter={() => setActive(flatIndex)}
                    onOpen={() => pickMessage(hit, { kind: "message", hit })}
                    data-search-hit={flatIndex === active ? "true" : undefined}
                  />
                );
              })}
              {messageHits.length > MESSAGE_ROWS && (
                <button
                  onClick={() => setShowAllMessages((v) => !v)}
                  className="flex w-full items-center justify-between px-3 py-1.5 text-left text-[11px] text-faint transition-colors hover:bg-card2/40 hover:text-muted"
                >
                  <span>
                    {showAllMessages
                      ? tr("search.collapseMessages")
                      : tr("search.moreMessages", {
                          count: messageHits.length - MESSAGE_ROWS,
                          indexed: server?.indexed ?? 0,
                        })}
                  </span>
                  {showAllMessages && (
                    <span>{tr("search.indexedSessions", { indexed: server?.indexed ?? 0 })}</span>
                  )}
                </button>
              )}
              {/* 没有「更多」可看时仍给出索引规模，便于判断消息检索是否就绪 */}
              {messageHits.length > 0 && messageHits.length <= MESSAGE_ROWS && server && (
                <div className="px-3 py-1 text-[10px] text-faint">
                  {tr("search.indexedSessions", { indexed: server.indexed })}
                </div>
              )}
              {/* 索引建立中且尚无消息命中：标题命中照常可用，这里只做说明 */}
              {server?.indexing && messageHits.length === 0 && (
                <div className="px-3 pb-1 pt-0.5 text-[10px] text-faint">
                  {tr("search.indexing")}
                </div>
              )}
              {!loading && !server?.indexing && messageHits.length === 0 && (
                <div className="px-3 py-1 text-[11px] text-faint">{tr("search.noMessageHits")}</div>
              )}
            </>
          )}
        </div>
        <div className="flex items-center justify-between gap-2 border-t border-line px-3 py-1.5 text-[10px] text-faint">
          <span className="truncate">{tr("search.footer")}</span>
          {needle && (
            <span className="shrink-0">
              {loading
                ? tr("search.loading")
                : server
                  ? tr("search.results", {
                      sessions: titleHits.length,
                      messages: messageHits.length,
                    })
                  : failed
                    ? tr("search.fallback")
                    : ""}
            </span>
          )}
        </div>
      </div>
    </div>
  );

  function onNavKey(e: React.KeyboardEvent) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((a) => Math.min(a + 1, Math.max(0, items.length - 1)));
      focusListRow();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((a) => Math.max(a - 1, 0));
      focusListRow();
    } else if (e.key === "Enter") {
      // 焦点在结果行（按钮）上时交给原生 click，避免同一结果打开两次。
      if (e.target instanceof HTMLElement && e.target.tagName === "BUTTON") return;
      if (items[active]) {
        e.preventDefault();
        pickItem(items[active]);
      }
    } else if (e.key === "Escape") {
      e.preventDefault();
      closePlain();
    }
  }

  /** 高亮行变化后把 DOM 焦点跟着挪（键盘可达最后一项）。 */
  function focusListRow() {
    const inputFocused = document.activeElement === inputRef.current;
    if (inputFocused) return;
    requestAnimationFrame(() => {
      const el = document.querySelector('[data-search-hit="true"]');
      if (el instanceof HTMLElement) el.focus();
    });
  }

  function renderSessionRows() {
    const row = (session: SessionMeta) => {
      const i = firstIndexOf(session.id);
      return (
        <SessionHitRow
          key={session.id}
          session={session}
          active={i === active}
          meta={rowMeta(session)}
          onMouseEnter={() => setActive(i)}
          onOpen={() => pickSession(session.id, { kind: "session", session })}
        />
      );
    };
    const section = (label: string, rows: SessionMeta[]) => (
      <>
        {rows.length > 0 && (
          <div data-search-group={label} className="px-3 pb-0.5 pt-1.5 text-[10px] font-medium text-faint">
            {label}
          </div>
        )}
        {rows.map(row)}
      </>
    );
    if (!needle) {
      return orderedSessions.map(row);
    }
    if (loading || noHits) return null;
    if (grouped) {
      return (
        <>
          {section(tr("search.sections.personal"), groups.personal)}
          {section(tr("search.sections.remote"), groups.remote)}
          {section(tr("search.sections.team"), groups.team)}
        </>
      );
    }
    return (
      <>
        <div className="px-3 pb-0.5 pt-1.5 text-[10px] font-medium text-faint">
          {tr("search.sections.sessions")}
        </div>
        {titleHits.length === 0 ? (
          <div className="px-3 py-1 text-[11px] text-faint">{tr("search.noSessionHits")}</div>
        ) : (
          titleHits.map(row)
        )}
      </>
    );
  }
}
