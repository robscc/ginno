"use client";
/**
 * MemoryP1Panel — 一个智能体的记忆 P1 面板容器（docs/memory-p1/contract.md §3/§7，panel 组）。
 *
 * props `{ agentId, refreshKey? }`；自行读取：status / pending proposals / changes / config / 历史会话。
 * 刷新时机（事件只是加速器）：打开时、window focus、`ginno:memory-changed`（agent_id 匹配或旧 payload 无 agent_id）、
 * 父面板 refreshKey 变化。
 * 跨智能体竞态：每次加载领序号（createRequestGuard），切换 agentId 后旧响应一律丢弃；写操作结束后同样校验。
 * 可访问性：状态 role=status / 错误 role=alert；操作结束焦点回到触发元素；全部原生控件可键盘操作。
 */
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  getP1Config, listChanges, listHistorySessionsPage, listProposals, getFactStatus, reviewProposal, saveP1Config, undoAutoSaved,
  type ChangeRecord, type FactStatus, type HistorySession, type MemoryP1Config, type Proposal,
} from "@/lib/api/memoryP1";
import { saveMemoryPolicyFields, type AgentWithPolicy } from "@/lib/api/agentMemory";
import { patchSession } from "@/lib/api/sessions";
import {
  autoMemoryFields, createRequestGuard, errorText, eventConcernsAgent, isCode, langOf, newUndoRequestId, type Lang,
} from "@/lib/memoryP1Panel";
import { AutoMemoryCard } from "./AutoMemoryCard";
import { useLocale } from "next-intl";
import { ChangesCard } from "./ChangesCard";
import { ConfigCard } from "./ConfigCard";
import { HistoryCard } from "./HistoryCard";
import { ProposalsCard, type ReviewCall } from "./ProposalsCard";
import { StatusCard, btn, card, label } from "./StatusCard";
import { fmt, p1t } from "./strings";

export interface MemoryP1PanelProps {
  agentId: string;
  agentRevision?: number;
  readOnly?: boolean;
  refreshKey?: number;
  page?: string;
  onDirty?: (dirty:boolean) => void;
  onCount?: (count:number) => void;
  policyLocked?: boolean;
  onAutoBusy?: (busy: boolean) => void;
  /** P1 侧写盘成功（审核接受 / 取代 / 合并、归档 / 恢复）后通知父面板重拉条目列表：
   *  取代 / 归档会改既有条目的 state，父列表不刷新就会继续显示「生效中」。 */
  onWritten?: () => void;
  /** 全自动开关保存成功后通知父面板重拉「记忆边界」里的策略下拉（两处显示同一份服务端策略） */
  onPolicyChanged?: (saved?: AgentWithPolicy) => void;
}

type Section = "status" | "proposals" | "changes" | "config" | "history";
type Load = Record<Section, "loading" | "ready" | "failed">;
const INIT_LOAD: Load = { status: "loading", proposals: "loading", changes: "loading", config: "loading", history: "loading" };

export default function MemoryP1Panel({ agentId, agentRevision, readOnly = false, refreshKey = 0, page, onCount, onDirty, onAutoBusy, policyLocked, onWritten, onPolicyChanged }: MemoryP1PanelProps) {
  const lang: Lang = langOf(useLocale());
  const t = p1t(lang);
  const guard = useRef(createRequestGuard());
  const latest = useRef<Partial<Record<Section, number>>>({});
  const reviewIds = useRef(new Map<string,string>());
  const [reviewDirty, setReviewDirty] = useState(false);
  const [configDirty, setConfigDirty] = useState(false);
  const [completed, setCompleted] = useState("");
  useEffect(() => { onDirty?.(reviewDirty || configDirty); }, [reviewDirty,configDirty,onDirty]);
  const [load, setLoad] = useState<Load>(INIT_LOAD);
  /** runtime 不带 P1 路由（旧 sidecar）：status 404 → 整块折叠成一行说明，不堆五个错误 */
  const [unavailable, setUnavailable] = useState(false);
  const [errs, setErrs] = useState<Partial<Record<Section, unknown>>>({});
  const [status, setStatus] = useState<FactStatus | null>(null);
  const [proposals, setProposals] = useState<Proposal[]>([]);
  useEffect(() => {onCount?.(proposals.length);}, [proposals,onCount]);
  const [changes, setChanges] = useState<ChangeRecord[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [config, setConfig] = useState<MemoryP1Config | null>(null);
  const [sessions, setSessions] = useState<HistorySession[]>([]);
  const [hasMoreHistory, setHasMoreHistory] = useState(false);
  const [loadingMoreHistory, setLoadingMoreHistory] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  /** Hindsight → 原生：切换成功并刷新历史后，对应行显示回执 */
  const [switchedNative, setSwitchedNative] = useState<ReadonlySet<string>>(() => new Set());
  const [notice, setNotice] = useState<{ kind: "status" | "alert"; text: string } | null>(null);
  const [stale, setStale] = useState<{ proposalId: string; currentRevision: number } | null>(null);
  const [configConflict, setConfigConflict] = useState(false);
  const [configSaved, setConfigSaved] = useState<number>();
  const trigger = useRef<HTMLElement | null>(null);

  /** 分区加载：某个分区失败不拖垮其它分区；序号守卫丢弃旧 agent 的响应。 */
  const loadSection = useCallback(async (which: Section[], token: number) => {
    for (const k of which) latest.current[k] = token;
    setErrs((e) => { const n = { ...e }; for (const k of which) delete n[k]; return n; });
    // 只对 which 里的分区发请求（工厂惰性建 promise）
    const jobs: Record<Section, [() => Promise<unknown>, (v: unknown) => void]> = {
      status: [() => getFactStatus(agentId), (v) => setStatus(v as FactStatus)],
      // 刷新提案列表时不清 stale：review 的 409 分支先 setStale 再 afterWrite（会重拉提案），
      // 在这里清掉会把「记忆已被修改 + 强制勾选」提示立刻擦掉（此前被 e2e 的 skip 掩盖，未被发现）。
      proposals: [() => listProposals(agentId, "pending"), (v) => { setProposals((v as { proposals: Proposal[] }).proposals); }],
      changes: [() => listChanges(agentId, { limit: 50 }), (v) => { const r = v as { changes: ChangeRecord[]; has_more: boolean }; setChanges(r.changes); setHasMore(r.has_more); }],
      config: [() => getP1Config(agentId), (v) => setConfig(v as MemoryP1Config)],
      history: [() => listHistorySessionsPage(agentId, { include_archived: true }), (v) => { const page = v as { sessions: HistorySession[]; has_more: boolean }; setSessions(page.sessions); setHasMoreHistory(page.has_more); }],
    };
    await Promise.all(which.map(async (k) => {
      const [start, apply] = jobs[k];
      try {
        const v = await start();
        if (latest.current[k] === token) { apply(v); setLoad((l) => ({ ...l, [k]: "ready" })); }
      } catch (err) {
        if (latest.current[k] !== token) return;
        setErrs((e) => ({ ...e, [k]: err }));
        setLoad((l) => ({ ...l, [k]: "failed" }));
        if (k === "status" && (err as { status?: number }).status === 404) setUnavailable(true);
      }
    }));
  }, [agentId]);

  // 切换智能体：清空全部旧状态后整页重载；卸载 / 再切换时作废在途序号。
  useEffect(() => {
    const currentGuard = guard.current;
    const token = currentGuard.begin();
    setLoad(INIT_LOAD);
    setStatus(null); setProposals([]); setChanges([]); setConfig(null); setSessions([]); setHasMoreHistory(false); setSelected(new Set()); setNotice(null); setStale(null);
    setConfigConflict(false); setConfigSaved(undefined); setUnavailable(false); setSwitchedNative(new Set());
    void loadSection(["status", "proposals", "changes", "config", "history"], token);
    return () => { latest.current = {}; currentGuard.begin(); };
  }, [agentId, loadSection]);

  // 父面板刷新条目列表（编辑 / 置顶 / 删除 / 归档）后静默刷新状态相关分区；首轮跳过。
  const firstKey = useRef(refreshKey);
  useEffect(() => {
    if (refreshKey === firstKey.current) return;
    const token = guard.current.begin();
    void loadSection(["status", "proposals", "changes", "config"], token);
  }, [refreshKey, loadSection]);

  useEffect(() => {
    const onChanged = (ev: Event) => {
      const detail = (ev as CustomEvent).detail;
      if (!eventConcernsAgent(detail, agentId)) return;
      const token = guard.current.begin();
      void loadSection(["status", "proposals", "changes"], token);
    };
    const onFocus = () => {
      const token = guard.current.begin();
      void loadSection(["status", "proposals", "changes", "config"], token);
    };
    window.addEventListener("ginno:memory-changed", onChanged as EventListener);
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("ginno:memory-changed", onChanged as EventListener);
      window.removeEventListener("focus", onFocus);
    };
  }, [agentId, loadSection]);

  const begin = () => { trigger.current = document.activeElement as HTMLElement | null; setBusy(true); setNotice(null); };
  const end = () => { setBusy(false); trigger.current?.focus(); };
  const afterWrite = async () => {
    // The parent refresh also advances refreshKey. Avoid racing a duplicate read.
    if (onWritten) { onWritten(); return; }
    const token = guard.current.begin();
    await loadSection(["status", "proposals", "changes"], token);
  };

  const review = async ({ proposal, action, body }: ReviewCall) => {
    begin();
    try {
      const key = JSON.stringify([proposal.id, action, body]);
      const request_id = reviewIds.current.get(key) ?? newUndoRequestId().replace(/^undo_/, "review_");
      reviewIds.current.set(key, request_id);
      const result = await reviewProposal(agentId, proposal.id, action, {...body, request_id});
      if (!result.ok) throw new Error(t.proposalsFailed);
      setCompleted(proposal.id);
      setProposals(rows => rows.filter(row => row.id !== proposal.id));
      setStale(null);
      setNotice({ kind: "status", text: `${t.proposalsTitle}：${t[action]}` });
      await afterWrite();
    } catch (err) {
      if (isCode(err, "memory_changed")) {
        setStale({ proposalId: proposal.id, currentRevision: (err as { body: { current_revision?: number } }).body.current_revision ?? proposal.base_revision });
        setNotice({ kind: "alert", text: errorText(err, lang) });
        await afterWrite();
      } else {
        setNotice({ kind: "alert", text: errorText(err, lang) });
      }
    } finally { end(); }
  };

  /** 全自动开关：一次 PUT 两字段（capture / write_target），服务端按现有策略合并其余键；成功后重拉状态。 */
  const toggleAuto = async (on: boolean) => {
    if (readOnly || agentRevision === undefined || policyLocked) return;
    begin(); onAutoBusy?.(true);
    try {
      const saved = await saveMemoryPolicyFields(agentId, autoMemoryFields(on), agentRevision);
      setNotice({ kind: "status", text: on ? t.autoOn : t.autoHintOff });
      if (onPolicyChanged) onPolicyChanged(saved);
      else await afterWrite();
    } catch (err) {
      setNotice({ kind: "alert", text: (err as {status?: number}).status === 409 ? t.policyConflict : `${t.autoSwitchFailed}：${errorText(err, lang)}` });
    } finally { end(); onAutoBusy?.(false); }
  };

  /** 撤销一次自动保存 / 自动纠正：没被动过的条目删除 / 还原旧正文；改动过的服务端 409，如实提示不覆盖。 */
  const undoAutoSave = async (change: ChangeRecord) => {
    begin();
    try {
      const r = await undoAutoSaved(agentId, change.id, newUndoRequestId());
      const count = r.removed.length + r.restored.length;
      const restored = r.restored.length ? ` ${t.undoRestored}` : "";
      setNotice({ kind: "status", text: `${fmt(t.undoDone, { removed: count })}${restored}` });
      await afterWrite();
    } catch (err) {
      setNotice({ kind: "alert", text: errorText(err, lang) });
    } finally { end(); }
  };

  /** Hindsight 会话 → 原生：只 PATCH 这个会话的 memory_mode；项目 Hindsight 设置不动、不导入、不双写。 */
  const switchNative = async (sessionId: string) => {
    const r = await patchSession(sessionId, { memory_mode: "native" });
    if (!r.ok) throw new Error(r.error || r.code || "patch failed");
    const token = guard.current.begin();
    void loadSection(["history", "status"], token);
  };

  const saveConfig = async (patch: Partial<MemoryP1Config>, version: number) => {
    begin(); setConfigConflict(false); setConfigSaved(undefined);
    latest.current.config = guard.current.begin();
    try {
      const saved = await saveP1Config(agentId, patch, version);
      latest.current.config = guard.current.begin(); setConfig(saved);
      setConfigSaved(saved.version);
    } catch (err) {
      if (isCode(err, "revision_conflict")) {
        setConfigConflict(true);
        try { setConfig(await getP1Config(agentId)); } catch { /* 下次刷新再试 */ }
      } else {
        setNotice({ kind: "alert", text: errorText(err, lang) });
      }
    } finally { end(); }
  };

  const loadMore = async () => {
    const last = changes[changes.length - 1];
    if (!last) return;
    const token = guard.current.begin();
    latest.current.changes = token;
    try {
      const r = await listChanges(agentId, { limit: 50, before_id: last.id });
      if (latest.current.changes === token) { setChanges((c) => [...c, ...r.changes]); setHasMore(r.has_more); }
    } catch (err) { setNotice({ kind: "alert", text: errorText(err, lang) }); }
  };

  const retry = () => {
    const token = guard.current.begin();
    void loadSection(["status", "proposals", "changes", "config", "history"], token);
  };

  /** 历史会话翻页：按 offset 续接（服务端 updated 倒序，翻页不重不漏）。 */
  const loadMoreHistory = async () => {
    if (loadingMoreHistory) return;
    setLoadingMoreHistory(true);
    const token = guard.current.begin();
    latest.current.history = token;
    try {
      const page = await listHistorySessionsPage(agentId, { include_archived: true, offset: sessions.length });
      if (latest.current.history === token) {
        setSessions((prev) => [...prev, ...page.sessions.filter((s) => !prev.some((p) => p.session_id === s.session_id))]);
        setHasMoreHistory(page.has_more);
      }
    } catch (err) {
      if (latest.current.history === token) setNotice({ kind: "alert", text: errorText(err, lang) });
    } finally {
      setLoadingMoreHistory(false);
    }
  };

  // Keep form state mounted when switching sections or refreshing in the background.
  const sectionPage = {status:"policy", config:"policy", history:"review", proposals:"review", changes:page === "shares" ? "shares" : "changes"};
  const sectionState = (k: Section, failedText: string, node: ReactNode) => <div hidden={!!page && page !== sectionPage[k]} className="space-y-3">
    {
    load[k] === "loading" ? <p role="status" className={`${label} mt-2`} data-testid={`mem-p1-${k}-loading`}>{t.panelLoading}</p>
      : load[k] === "failed" ? (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-red-600 night:text-red-400" data-testid={`mem-p1-${k}-error`}>
          <span>{failedText}{errs[k] ? `：${errorText(errs[k], lang)}` : ""}</span>
          <button type="button" className={btn} onClick={retry}>{t.retry}</button>
        </div>
      ) : null}
    {node}
  </div>;

  if (unavailable && !config && !proposals.length && !reviewDirty) {
    return (
      <section aria-label={t.panelTitle} data-testid="mem-p1-panel" data-agent-id={agentId} data-unavailable="true" className="mt-4">
        <h2 className="sr-only">{t.panelTitle}</h2>
        <p data-testid="mem-p1-unavailable" className={`${label} mt-1`}>{t.unavailable}</p>
      </section>
    );
  }

  const cap = status?.contract.limits.max_history_sessions_per_run ?? 20;

  return (
    <section aria-label={t.panelTitle} data-testid="mem-p1-panel" data-agent-id={agentId} data-busy={busy} hidden={!!page && !["review","policy","changes","shares"].includes(page)} className="mt-4 space-y-4">
      <h2 className="sr-only">{t.panelTitle}</h2>
      {notice && <p role={notice.kind} data-testid="mem-p1-notice" className={notice.kind === "alert" ? "text-xs text-red-600 night:text-red-400" : "text-xs text-txt"}>{notice.text}</p>}
      {sectionState("status", t.statusFailed, status && (
        <>
          <AutoMemoryCard status={status} lang={lang} busy={readOnly || busy || !!policyLocked || agentRevision === undefined} onToggle={(on) => void toggleAuto(on)} />
          <StatusCard status={status} lang={lang} now={Date.now() / 1000} />
        </>
      ))}
      {sectionState("proposals", t.proposalsFailed,
        <ProposalsCard onDirty={setReviewDirty} completed={completed} proposals={proposals} lang={lang} busy={readOnly || busy} stale={stale} onReview={(c) => void review(c)} />)}
      {sectionState("changes", t.changesFailed,
        <ChangesCard readOnly={readOnly} agentId={agentId} shares={page === "shares"} changes={page === "shares" ? changes.filter(c => c.target === "share") : changes} hasMore={hasMore} lang={lang} busy={busy} onLoadMore={() => void loadMore()}
          onUndo={(c) => void undoAutoSave(c)} onError={(e) => setNotice({ kind: "alert", text: errorText(e, lang) })} />)}
      {sectionState("history", t.historyFailed,
        <HistoryCard readOnly={readOnly} agentId={agentId} sessions={sessions} selected={selected} cap={cap} lang={lang} busy={busy}
          onSelectionChange={setSelected} onDistilled={() => { void afterWrite(); }}
          hasMore={hasMoreHistory} loadingMore={loadingMoreHistory} onLoadMore={() => void loadMoreHistory()}
          onSwitchNative={switchNative} switched={switchedNative}
          onSwitched={(sid) => setSwitchedNative((prev) => new Set([...prev, sid]))} />)}
      {sectionState("config", t.configFailed, config && (
        <div className="relative">
          <ConfigCard onDirty={setConfigDirty} saved={configSaved} config={config} lang={lang} busy={readOnly || busy} conflict={configConflict} onSave={(p, v) => void saveConfig(p, v)} />
          {configSaved !== undefined && configSaved === config.version && !configDirty && <span role="status" data-testid="mem-p1-config-saved" className="ml-2 text-xs text-txt">{t.configSaved}</span>}
        </div>
      ))}
      {load.status === "ready" && !status && <div className={card} data-testid="mem-p1-empty"><p className={label}>{t.statusMissing}</p></div>}
    </section>
  );
}
