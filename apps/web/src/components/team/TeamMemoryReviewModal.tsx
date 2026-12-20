"use client";

/**
 * 团队记忆审核弹窗（P06 × P08，接 api/team_memory.py）——TeamMemoryModal 只管
 * notes.md / TEAM.md 的直编，候选与授权此前没有入口。
 *
 * 两页：
 *  1. 待审候选：团队回合（主会话 / 成员实例）采集到的内容只躺在候选文件里，
 *     这里逐条预览 → 接受 / 拒绝。接受默认进**该实例**的 notes；进 TEAM.md
 *     （全员可见）必须二次确认（React 自绘确认步，不用原生对话框——webview 里
 *     不可靠，见 useEscClose 纪律）。
 *  2. 私有条目授权：每群、每个成员实例（含主会话）各自明确勾选条目；保存即
 *     PUT 全量列表，清空即撤销。角色总开关 team_private 就地切换并说明关闭后的
 *     实际影响（授权保留但读不到）。常驻提示授权范围与私人内容公开风险。
 *
 * 不串回包：所有读取带序号（seq），切换团队（组件按 team.id 作 key 重挂载）、
 * 切换成员、关闭弹窗后到达的旧响应一律丢弃；写操作只按当前 team.id 发出。
 *
 * 文案：本地双语字典（同 AgentMemoryPanel，不占共享 next-intl catalog）。
 */
import { useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import type { Team } from "@/lib/types";
import {
  ApiError, getAgentWithPolicy, listAgentMemories, listTeamMemoryCandidates,
  listTeamPrivateMemoryGrants, normalizePolicy, reviewTeamMemoryCandidates, saveMemoryPolicy,
  setMainPrivateMemory, setMemberPrivateMemory,
  type MemoryEntry, type MemoryPolicy, type TeamMemoryCandidate, type TeamPrivateMemoryGrant,
} from "@/lib/api/agentMemory";
import { useEscClose } from "./useEscClose";

const STR = {
  zh: {
    title: "团队记忆审核", hint: "团队回合只产生候选，不自动成为任何记忆。接受前请核对来源与内容。",
    tabCandidates: "待审候选", tabGrants: "私有记忆授权",
    empty: "没有待审候选", loading: "加载中…", failed: "读取失败", retry: "重试",
    mainSource: "主会话 / 话题", memberSource: "成员实例", agent: "智能体",
    toNotes: "→ 该实例笔记", toTeam: "→ 团队共享 TEAM.md（全员可见）", cited: "已引用来源",
    acceptNotes: "接受为实例笔记", acceptTeam: "共享到团队", reject: "拒绝",
    selectAll: "全选", clearSel: "取消选择", selected: "已选 {n} 条",
    acceptSelected: "接受所选为实例笔记", shareSelected: "共享所选到团队", rejectSelected: "拒绝所选",
    confirmTitle: "确认共享到团队记忆？",
    confirmBody: "将写入 TEAM.md，本团队全部成员与主会话的每一轮都会读到。内容里若有私人信息（个人偏好、账号、联系方式、未公开结论），会随之对全团队公开。此操作不会同步撤销，只能在 TEAM.md 里手动删除该行。",
    confirmYes: "确认共享 {n} 条到 TEAM.md", confirmNo: "返回",
    doneAccepted: "已接受 {n} 条", doneShared: "已共享 {n} 条到 TEAM.md", doneRejected: "已拒绝 {n} 条",
    conflict: "这些候选已被处理或已不存在，列表已刷新",
    grantsHint: "授权范围：仅本群、仅该成员实例、仅勾选的条目。别的群、别的实例不受影响。",
    risk: "风险提示：被授权成员的回复、投递给其他成员的内容或团队共享笔记，可能把这些私人内容公开出去。更新、删除条目或移除成员后授权自动失效。",
    mainScope: "主会话", grantOf: "授权给：{name}", none: "未授权任何条目",
    switchOn: "总开关：允许该智能体的私有记忆被本群读取",
    switchOff: "总开关已关闭：即使下面有授权，该成员在本群也读不到任何私有条目（授权保留，重新开启后立即生效）。",
    switchOnHint: "总开关已开启：仅下面勾选的条目、仅在本群、仅该成员实例可读。",
    noAgent: "该会话未绑定智能体：没有可授权的私有记忆，也无法打开总开关。",
    noEntries: "该智能体暂无私有条目", stale: "{n} 条授权已失效（条目已更新或删除）",
    saveGrant: "确认授权 {n} 条", revoke: "撤销全部授权", unsaved: "有未保存的勾选",
    saved: "授权已保存", revoked: "授权已撤销", switchSaved: "总开关已更新", close: "关闭",
  },
  en: {
    title: "Team memory review", hint: "Team turns only produce candidates; nothing becomes memory automatically. Check source and content before accepting.",
    tabCandidates: "Candidates", tabGrants: "Private memory grants",
    empty: "No pending candidates", loading: "Loading…", failed: "Failed to load", retry: "Retry",
    mainSource: "Main session / topic", memberSource: "Member instance", agent: "agent",
    toNotes: "→ this instance's notes", toTeam: "→ shared TEAM.md (visible to everyone)", cited: "cited",
    acceptNotes: "Accept as instance note", acceptTeam: "Share to team", reject: "Reject",
    selectAll: "Select all", clearSel: "Clear selection", selected: "{n} selected",
    acceptSelected: "Accept selected as notes", shareSelected: "Share selected to team", rejectSelected: "Reject selected",
    confirmTitle: "Share to team memory?",
    confirmBody: "This writes to TEAM.md, which every member and the main session read on every turn. Anything private in it (personal preferences, accounts, contacts, unpublished conclusions) becomes visible to the whole team. It cannot be undone here — the line must be removed from TEAM.md by hand.",
    confirmYes: "Confirm: share {n} to TEAM.md", confirmNo: "Back",
    doneAccepted: "Accepted {n}", doneShared: "Shared {n} to TEAM.md", doneRejected: "Rejected {n}",
    conflict: "Those candidates were already resolved or no longer exist; the list was refreshed",
    grantsHint: "Scope: this team only, this member instance only, the ticked entries only. Other teams and instances are unaffected.",
    risk: "Risk: the granted member's replies, deliveries to other members or shared notes may expose this private content. Grants lapse when the entry is changed or deleted or the member removed.",
    mainScope: "Main session", grantOf: "Granted to: {name}", none: "No entries granted",
    switchOn: "Master switch: allow this agent's private memory to be read in this team",
    switchOff: "Master switch is off: even with grants below, this member reads no private entries in this team (grants are kept and apply again once switched on).",
    switchOnHint: "Master switch is on: only the entries ticked below, only in this team, only for this member instance.",
    noAgent: "This session has no bound agent: there is no private memory to grant and no master switch to flip.",
    noEntries: "This agent has no private entries yet", stale: "{n} grants are stale (entry changed or deleted)",
    saveGrant: "Confirm grant of {n}", revoke: "Revoke all", unsaved: "Unsaved selection",
    saved: "Grant saved", revoked: "Grant revoked", switchSaved: "Master switch updated", close: "Close",
  },
} as const;

type GrantRow = {
  scope: string; instanceId: string; label: string; agentId: string;
  granted: string[]; stale: string[];
  policy: MemoryPolicy | null; entries: MemoryEntry[] | null;
  chosen: Set<string>; loading: boolean; failed: boolean;
  /** 总开关切换的乐观值：保存期间受控框先反映点击，成功后落到 policy、失败回滚 */
  switchOverride: boolean | null;
};

export function TeamMemoryReviewModal({ team, onClose, onChanged }: {
  team: Team; onClose: () => void; onChanged?: () => void;
}) {
  const zh = useLocale() !== "en";
  const t = STR[zh ? "zh" : "en"];
  const fmt = (s: string, n: number) => s.replace("{n}", String(n));
  const [tab, setTab] = useState<"candidates" | "grants">("candidates");
  const [cands, setCands] = useState<TeamMemoryCandidate[] | null>(null);
  const [candsFailed, setCandsFailed] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirmTeam, setConfirmTeam] = useState<string[] | null>(null);
  const [batchConfirm, setBatchConfirm] = useState(false);
  const [rows, setRows] = useState<GrantRow[] | null>(null);
  const [grantsFailed, setGrantsFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: "status" | "alert"; text: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  // 不串回包：团队级读取序号 + 每个授权范围各自的读取序号。
  const seq = useRef(0);
  const grantSeq = useRef(new Map<string, number>());
  useEscClose(onClose);

  const teamId = team.id;
  const members = team.members ?? [];
  const memberOf = (iid: string) => members.find((m) => m.instance_id === iid);

  const loadCandidates = async () => {
    const n = ++seq.current;
    try {
      const r = await listTeamMemoryCandidates(teamId);
      if (n !== seq.current) return;
      setCands(r.candidates); setCandsFailed(false);
      setSelected((old) => new Set([...old].filter((id) => r.candidates.some((c) => c.id === id))));
    } catch {
      if (n === seq.current) setCandsFailed(true);
    }
  };

  useEffect(() => {
    let alive = true;
    const gs = grantSeq.current;
    setCands(null); setRows(null); setNotice(null); setConfirmTeam(null); setBatchConfirm(false); setSelected(new Set());
    void loadCandidates().then(async () => {
      // 授权页数据与候选页同一序号域：切换后到达的旧响应被丢弃。
      const n = seq.current;
      try {
        const g = await listTeamPrivateMemoryGrants(teamId);
        if (!alive || n !== seq.current) return;
        const built: GrantRow[] = g.grants.map((x: TeamPrivateMemoryGrant) => ({
          scope: x.scope,
          instanceId: x.scope.startsWith("member:") ? x.scope.slice(7) : "",
          label: x.scope === "main" ? t.mainScope : (memberOf(x.scope.slice(7))?.display_name ?? x.scope.slice(7)),
          agentId: x.agent_id, granted: x.entries, stale: x.stale_entries,
          policy: null, entries: null, chosen: new Set(x.entries), loading: true, failed: false, switchOverride: null,
        }));
        setRows(built);
        await Promise.all(built.map((row) => loadEntries(row)));
      } catch {
        if (alive && n === seq.current) setGrantsFailed(true);
      }
    });
    return () => { alive = false; seq.current += 1; gs.clear(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [teamId, attempt]);

  async function loadEntries(row: GrantRow) {
    const n = (grantSeq.current.get(row.scope) ?? 0) + 1;
    grantSeq.current.set(row.scope, n);
    const patch = (p: Partial<GrantRow>) => setRows((old) => (old ? old.map((r) => (r.scope === row.scope ? { ...r, ...p } : r)) : old));
    try {
      const [list, agent] = await Promise.all([listAgentMemories(row.agentId), getAgentWithPolicy(row.agentId)]);
      if (grantSeq.current.get(row.scope) !== n) return;
      patch({ entries: list.entries, policy: normalizePolicy(agent.memory_policy), loading: false, failed: false });
    } catch {
      if (grantSeq.current.get(row.scope) !== n) return;
      patch({ loading: false, failed: true });
    }
  }

  // 切页时重读：候选可能来自刚跑完的团队回合；条目 / 策略可能在智能体面板里刚改过。
  // 不能拿打开弹窗那一刻的旧列表去授权或审核。
  useEffect(() => {
    if (tab === "candidates") void loadCandidates();
    if (tab === "grants" && rows) void Promise.all(rows.filter((r) => r.agentId).map((r) => loadEntries(r)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  const run = async (fn: () => Promise<void>, okText?: string) => {
    setBusy(true); setNotice(null);
    try {
      await fn();
      if (okText) setNotice({ kind: "status", text: okText });
    } catch (err) {
      const e = err as ApiError;
      setNotice({ kind: "alert", text: e.code === "unknown_or_resolved_candidates" ? t.conflict : (e.message || t.failed) });
    } finally {
      setBusy(false);
    }
  };

  const review = async (ids: string[], action: "accept" | "reject", target: "notes" | "team" = "notes") => {
    await reviewTeamMemoryCandidates(teamId, ids, action, target);
    setSelected(new Set()); setConfirmTeam(null); setBatchConfirm(false);
    await loadCandidates();
    onChanged?.();
  };

  const toggle = (id: string, on: boolean) => setSelected((old) => {
    const next = new Set(old); if (on) next.add(id); else next.delete(id); return next;
  });

  const sel = cands?.filter((c) => selected.has(c.id)) ?? [];
  const selNotes = sel.filter((c) => c.instance_id).map((c) => c.id);
  const selAll = sel.map((c) => c.id);

  const patchRow = (scope: string, p: Partial<GrantRow>) =>
    setRows((old) => (old ? old.map((r) => (r.scope === scope ? { ...r, ...p } : r)) : old));

  const saveGrant = async (row: GrantRow) => {
    await (row.scope === "main"
      ? setMainPrivateMemory(teamId, [...row.chosen])
      : setMemberPrivateMemory(teamId, row.instanceId, [...row.chosen]));
    patchRow(row.scope, { granted: [...row.chosen] });
    await loadCandidates();
    onChanged?.();
  };

  const revokeGrant = (row: GrantRow) => run(async () => {
    await saveGrant({ ...row, chosen: new Set() });
  }, t.revoked);

  const flipSwitch = (row: GrantRow, on: boolean) => run(async () => {
    if (!row.policy) return;
    patchRow(row.scope, { switchOverride: on });
    try {
      const agent = await saveMemoryPolicy(row.agentId, { ...row.policy, team_private: on });
      patchRow(row.scope, { policy: normalizePolicy(agent?.memory_policy), switchOverride: null });
    } catch (err) {
      patchRow(row.scope, { switchOverride: null });
      setNotice({ kind: "alert", text: (err as Error).message || t.failed });
    }
  }, t.switchSaved);

  const label = "text-xs text-muted";
  const btn = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2 disabled:opacity-50";
  const btnPrimary = "inline-flex min-h-8 items-center gap-1.5 rounded-md bg-violet px-3 text-xs font-medium text-white disabled:opacity-50";
  const btnWarn = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-amber-500/60 px-3 text-xs text-amber-700 hover:bg-amber-500/10 disabled:opacity-50 dark:text-amber-400";

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-3 sm:p-4" onMouseDown={onClose}
      role="dialog" aria-modal="true" aria-label={t.title} data-testid="team-memory-modal">
      <div className="flex max-h-[90vh] w-full max-w-2xl flex-col rounded-xl border border-line bg-card p-3 shadow-2xl sm:p-4"
        onMouseDown={(e) => e.stopPropagation()}>
        <div className="text-sm font-semibold text-txt">{t.title} · {team.name}</div>
        <div className="mt-1 text-[11px] leading-relaxed text-faint">{t.hint}</div>
        <div role="tablist" className="mt-3 flex gap-2">
          <button role="tab" aria-selected={tab === "candidates"} data-testid="tmm-tab-candidates" onClick={() => setTab("candidates")}
            className={`rounded-md px-3 py-1.5 text-xs ${tab === "candidates" ? "bg-violet/15 text-violet" : "text-muted hover:text-txt"}`}>
            {t.tabCandidates}{cands ? ` (${cands.length})` : ""}
          </button>
          <button role="tab" aria-selected={tab === "grants"} data-testid="tmm-tab-grants" onClick={() => setTab("grants")}
            className={`rounded-md px-3 py-1.5 text-xs ${tab === "grants" ? "bg-violet/15 text-violet" : "text-muted hover:text-txt"}`}>
            {t.tabGrants}
          </button>
        </div>

        <div className="mt-3 min-h-0 flex-1 overflow-y-auto pr-1" data-testid="tmm-body">
          {tab === "candidates" && (candsFailed ? (
            <p role="alert" className="flex items-center gap-2 text-xs text-danger">{t.failed}
              <button className={btn} onClick={() => setAttempt((n) => n + 1)}>{t.retry}</button></p>
          ) : !cands ? <p role="status" className={label}>{t.loading}</p> : cands.length === 0 ? (
            <p className={label} data-testid="tmm-empty">{t.empty}</p>
          ) : (
            <>
            <div className="mb-2 flex flex-wrap items-center gap-2" data-testid="tmm-toolbar">
              <button className={btn} disabled={busy} onClick={() => setSelected(new Set(cands.map((c) => c.id)))}>{t.selectAll}</button>
              <button className={btn} disabled={busy || selected.size === 0} onClick={() => setSelected(new Set())}>{t.clearSel}</button>
              <span className={label}>{fmt(t.selected, selected.size)}</span>
              <button data-testid="tmm-accept-selected" className={btn} disabled={busy || selNotes.length === 0}
                onClick={() => void run(() => review(selNotes, "accept"), fmt(t.doneAccepted, selNotes.length))}>{t.acceptSelected}</button>
              <button data-testid="tmm-share-selected" className={btnWarn} disabled={busy || selAll.length === 0}
                onClick={() => setBatchConfirm(true)}>{t.shareSelected}</button>
              <button data-testid="tmm-reject-selected" className={btn} disabled={busy || selAll.length === 0}
                onClick={() => void run(() => review(selAll, "reject"), fmt(t.doneRejected, selAll.length))}>{t.rejectSelected}</button>
            </div>
            {batchConfirm && selAll.length > 0 && (
              <div role="alertdialog" aria-label={t.confirmTitle} data-testid="tmm-team-confirm-batch"
                className="mb-2 rounded-lg border border-amber-500/60 bg-amber-500/10 p-2.5 text-xs">
                <p className="font-medium text-txt">{t.confirmTitle}</p>
                <p className="mt-1 leading-relaxed text-txt">{t.confirmBody}</p>
                <div className="mt-2 flex flex-wrap gap-2">
                  <button data-testid="tmm-team-confirm-yes" className={btnWarn} disabled={busy}
                    onClick={() => void run(() => review(selAll, "accept", "team"), fmt(t.doneShared, selAll.length))}>
                    {fmt(t.confirmYes, selAll.length)}</button>
                  <button data-testid="tmm-team-confirm-no" className={btn} disabled={busy} onClick={() => setBatchConfirm(false)}>{t.confirmNo}</button>
                </div>
              </div>
            )}
            <ul className="space-y-2">
              {cands.map((c) => {
                const toTeam = !c.instance_id;
                const m = c.instance_id ? memberOf(c.instance_id) : undefined;
                return (
                  <li key={c.id} data-testid="tmm-candidate" data-cid={c.id}
                    className="rounded-lg border border-line bg-card2/40 p-2.5">
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-faint">
                      <label className="flex items-center gap-1.5">
                        <input type="checkbox" data-testid="tmm-select" className="h-4 w-4 accent-primary" aria-label={t.selectAll}
                          checked={selected.has(c.id)} disabled={busy} onChange={(e) => toggle(c.id, e.target.checked)} />
                      </label>
                      <span>{toTeam ? t.mainSource : `${t.memberSource} · ${m?.display_name ?? c.instance_id}`}</span>
                      <span>{t.agent}: {c.agent_id}</span>
                      {c.cited && <span>{t.cited}</span>}
                      <span>{toTeam ? t.toTeam : t.toNotes}</span>
                    </div>
                    <p className="mt-1.5 whitespace-pre-wrap break-words text-sm text-txt">{c.content}</p>
                    {confirmTeam?.includes(c.id) ? (
                      <div role="alertdialog" aria-label={t.confirmTitle} data-testid="tmm-team-confirm"
                        className="mt-2 rounded-lg border border-amber-500/60 bg-amber-500/10 p-2.5 text-xs">
                        <p className="font-medium text-txt">{t.confirmTitle}</p>
                        <p className="mt-1 leading-relaxed text-txt">{t.confirmBody}</p>
                        <div className="mt-2 flex flex-wrap gap-2">
                          <button data-testid="tmm-team-confirm-yes" className={btnWarn} disabled={busy}
                            onClick={() => void run(() => review([c.id], "accept", "team"), fmt(t.doneShared, 1))}>{fmt(t.confirmYes, 1)}</button>
                          <button data-testid="tmm-team-confirm-no" className={btn} disabled={busy}
                            onClick={() => setConfirmTeam(null)}>{t.confirmNo}</button>
                        </div>
                      </div>
                    ) : (
                      <div className="mt-2 flex flex-wrap gap-2">
                        {toTeam ? (
                          <button data-testid="tmm-accept-team" className={btnWarn} disabled={busy}
                            onClick={() => setConfirmTeam([c.id])}>{t.acceptTeam}</button>
                        ) : (
                          <button data-testid="tmm-accept-notes" className={btn} disabled={busy}
                            onClick={() => void run(() => review([c.id], "accept"), fmt(t.doneAccepted, 1))}>{t.acceptNotes}</button>
                        )}
                        <button data-testid="tmm-reject" className={btn} disabled={busy}
                          onClick={() => void run(() => review([c.id], "reject"), fmt(t.doneRejected, 1))}>{t.reject}</button>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
            </>
          ))}

          {tab === "grants" && (grantsFailed ? (
            <p role="alert" className="flex items-center gap-2 text-xs text-danger">{t.failed}
              <button className={btn} onClick={() => setAttempt((n) => n + 1)}>{t.retry}</button></p>
          ) : !rows ? <p role="status" className={label}>{t.loading}</p> : (
            <div className="space-y-3">
              <p className="text-[11px] leading-relaxed text-faint" data-testid="tmm-grants-hint">{t.grantsHint}</p>
              <p className="rounded-lg border border-amber-500/40 bg-amber-500/5 px-2.5 py-1.5 text-[11px] leading-relaxed text-txt" data-testid="tmm-grant-risk">{t.risk}</p>
              {rows.map((row) => {
                const on = row.switchOverride ?? !!row.policy?.team_private;
                const dirty = [...row.chosen].sort().join() !== [...row.granted].sort().join();
                return (
                  <div key={row.scope} data-testid="tmm-grant" data-scope={row.scope} data-agent-id={row.agentId}
                    className="rounded-lg border border-line bg-card2/40 p-2.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-txt">{t.grantOf.replace("{name}", row.label)}</span>
                      <span className="font-mono text-[11px] text-faint">{row.agentId}</span>
                      {row.policy && (
                        <label className="ml-auto flex items-center gap-1.5 text-[11px] text-txt">
                          <input type="checkbox" data-testid="tmm-team-private" className="h-4 w-4 accent-primary"
                            checked={on} disabled={busy} onChange={(e) => void flipSwitch(row, e.target.checked)} />
                          {t.switchOn}
                        </label>
                      )}
                    </div>
                    <p data-testid="tmm-switch-state" className={`mt-1 text-[11px] leading-relaxed ${on ? "text-muted" : "text-amber-700 dark:text-amber-400"}`}>
                      {on ? t.switchOnHint : t.switchOff}
                    </p>
                    {row.stale.length > 0 && <p className="mt-1 text-[11px] text-faint">{fmt(t.stale, row.stale.length)}</p>}
                    {!row.agentId ? <p className={`${label} mt-2`} data-testid="tmm-grant-no-agent">{t.noAgent}</p> : row.loading ? <p className={`${label} mt-2`}>{t.loading}</p> : row.failed ? (
                      <p className={`${label} mt-2`}>{t.failed} <button className={btn} onClick={() => void loadEntries(row)}>{t.retry}</button></p>
                    ) : !row.entries || row.entries.length === 0 ? (
                      <p className={`${label} mt-2`}>{t.noEntries}</p>
                    ) : (
                      <ul className="mt-2 divide-y divide-line">
                        {row.entries.map((en) => (
                          <li key={en.id} data-testid="tmm-entry" data-entry-id={en.id} className="flex items-start gap-2 py-1.5 text-sm text-txt">
                            <input type="checkbox" data-testid="tmm-entry-check" className="mt-1 h-4 w-4 shrink-0 accent-primary"
                              aria-label={en.text} checked={row.chosen.has(en.id)} disabled={busy}
                              onChange={(e) => patchRow(row.scope, {
                                chosen: e.target.checked ? new Set([...row.chosen, en.id]) : new Set([...row.chosen].filter((i) => i !== en.id)),
                              })} />
                            <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{en.text}</span>
                          </li>
                        ))}
                      </ul>
                    )}
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <button data-testid="tmm-grant-save" className={btnPrimary}
                        disabled={busy || !row.agentId || row.loading || !!row.failed || !dirty}
                        onClick={() => void run(() => saveGrant(row), t.saved)}>{fmt(t.saveGrant, row.chosen.size)}</button>
                      <button data-testid="tmm-grant-revoke" className={btn} disabled={busy || row.loading || row.granted.length === 0}
                        onClick={() => void revokeGrant(row)}>{t.revoke}</button>
                      {dirty && <span className="text-[11px] text-faint">{t.unsaved}</span>}
                    </div>
                  </div>
                );
              })}
            </div>
          ))}
        </div>

        {notice && <p role={notice.kind} data-testid="tmm-notice" className={`mt-2 text-xs ${notice.kind === "alert" ? "text-danger" : "text-txt"}`}>{notice.text}</p>}
        <div className="mt-3 flex justify-end">
          <button onClick={onClose} className={btn}>{t.close}</button>
        </div>
      </div>
    </div>
  );
}
