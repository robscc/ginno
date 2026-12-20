"use client";

/**
 * AgentMemoryPanel — 一个智能体的私有记忆面板（agent-product-review 技术方案 v1.3 §6）。
 *
 * 默认导出，props `{ agentId }`；组件自行读取与保存，不依赖 AgentsSettings 的
 * 选中态/草稿。三块：
 *  1. 记忆边界（memory_policy）：读私有 / 读全局 / 采集 / 写入去向 / 团队实例 / Hindsight
 *  2. 私有条目：列表 + 新建 + 编辑（If-Match 版本，冲突 409 不覆盖）+ 软删除 + 显式分享 + 旧文件导入
 *  3. 提炼待审：私有池 → 草稿 → 接受/拒绝（接受只写本智能体，绝不进全局）
 *
 * 可访问性：所有控件有可见标签；状态用 role="status"/"alert"；操作后焦点回到触发按钮。
 * 文案：本地双语字典（不占用共享 next-intl catalog，避免并行改 catalog 冲突）。
 */
import { useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { Plus, Share2, Trash2, Upload } from "lucide-react";
import { getMemory } from "@/lib/api/knowledge";
import {
  acceptAgentDraft, buildAgentDraft, createAgentMemory, deleteAgentMemory, getAgentWithPolicy,
  importAgentMemory, listAgentDrafts, listAgentMemories, normalizePolicy, policyWarnings,
  rejectAgentDraft, saveMemoryPolicy, shareAgentMemory, updateAgentMemory,
  type AgentDraft, type MemoryEntry, type MemoryPolicy,
} from "@/lib/api/agentMemory";
import { EntryP1Meta } from "./memoryP1/EntryP1Meta";
import MemoryP1Panel from "./memoryP1/MemoryP1Panel";
import { errorText, langOf } from "@/lib/memoryP1Panel";

export interface AgentMemoryPanelProps { agentId: string }

type DraftCall = { draft?: AgentDraft; draft_exists?: boolean; pool_entries?: number; message?: string };

const STR = {
  zh: {
    manualReview: "手动提炼（提炼待审）", manualReviewNote: "这里的草稿只在你点「生成待审草稿」时产生，接受后才成为记忆；与后台自动保存是两条独立的路径。",
    title: "记忆边界", entries: "私有记忆", privateScope: "仅本智能体可读 · 不在全局 MEMORY.md 里", review: "提炼待审",
    read_private: "读取本人私有记忆", read_global: "读取全局共享记忆", capture: "自动采集对话",
    captureAuto: "采集回合，提炼后先审核（默认）", captureAutoSave: "采集回合，提炼成功后自动存入本人私有记忆（需写入去向为「本人记忆」；不发布、不共享）",
    captureReview: "不采集回合，仅显式要求记住时进候选", captureOff: "不采集",
    write_target: "写入去向（显式保存与提炼结果）",
    writeReview: "先审（默认）：显式保存与提炼结果都只做候选，接受后才成为记忆",
    writeAgent: "本人记忆：显式保存直接写入本人私有记忆；配合「自动保存」时提炼结果不经审核",
    team_private: "团队实例可读本记忆（默认关闭：团队隔离）",
    hindsight_write: "团队实例可写 Hindsight 项目 Bank（默认关闭）",
    save: "保存边界", saved: "已保存", saveFailed: "保存被拒", conflict: "条目已被修改，已刷新为最新版本，未覆盖",
    newText: "新条目内容", add: "添加", pinned: "固定", legacy: "旧文件（只读）", importIt: "导入",
    share: "分享到全局", shared: "已分享到全局记忆", del: "删除", deleted: "已删除",
    empty: "暂无私有条目", loading: "加载中…", retry: "重试", failed: "读取失败",
    pool: "待提炼样本", build: "生成待审草稿", accept: "接受为本记忆", reject: "拒绝（保留样本）",
    accepted: "已接受为本记忆条目", rejected: "已拒绝，样本保留", draftChanged: "草稿基于旧版本，请重新生成",
    draftEmpty: "样本不足（至少 3 条）", draftEditText: "提炼后要记住的内容（样本原文只是参考，请改写成结论）", draftEditPlaceholder: "写下要长期保留的结论…", draftPending: "待审草稿", noDraft: "暂无待审草稿",
    source: "来源会话", rev: "版本", edit: "编辑", cancel: "取消", saveEntry: "保存条目", confirmDel: "删除这条记忆？删除后同 id 不会复活。",
    confirmShare: "把这条私有记忆复制到全局 MEMORY.md？公开后其他智能体可读。",
    globalTitle: "全局共享副本", globalScope: "MEMORY.md · 所有智能体可读 · 与上面的私有条目是两份独立文件",
    globalEmpty: "本智能体没有分享到全局的副本", globalFailed: "全局副本读取失败",
    globalOriginAlive: "私有原件仍在上方", globalOriginDeleted: "私有原件已删除，只剩这份全局副本",
  },
  en: {
    manualReview: "Manual distillation (review)", manualReviewNote: "Drafts here are created only when you click \"Build draft\" and become memory after you accept; independent of background automatic saves.",
    title: "Memory boundaries", entries: "Private memory", privateScope: "Only this agent can read these · not in the global MEMORY.md", review: "Distillation review",
    read_private: "Read this agent's private memory", read_global: "Read global shared memory", capture: "Capture turns",
    captureAuto: "Capture turns; distill → review first (default)", captureAutoSave: "Capture turns; auto-save distilled facts to own private memory (needs write target \"own memory\"; never published or shared)",
    captureReview: "No passive capture; only explicit save requests become candidates", captureOff: "Do not capture",
    write_target: "Write target (explicit saves and distillation)",
    writeReview: "Review first (default): explicit saves and distilled facts stay candidates until accepted",
    writeAgent: "Own memory: explicit saves go straight into this agent's private memory; with auto-save, distilled facts skip review",
    team_private: "Team instances may read this memory (off by default: team isolation)",
    hindsight_write: "Team instances may write the Hindsight project bank (off by default)",
    save: "Save boundaries", saved: "Saved", saveFailed: "Save rejected", conflict: "Entry changed elsewhere; refreshed to the latest version, nothing overwritten",
    newText: "New entry", add: "Add", pinned: "Pinned", legacy: "Legacy file (read-only)", importIt: "Import",
    share: "Share to global", shared: "Shared to global memory", del: "Delete", deleted: "Deleted",
    empty: "No private entries yet", loading: "Loading…", retry: "Retry", failed: "Failed to load",
    pool: "Samples awaiting distillation", build: "Build review draft", accept: "Accept into memory", reject: "Reject (keep samples)",
    accepted: "Accepted as a private entry", rejected: "Rejected, samples kept", draftChanged: "Draft is based on an older revision; build it again",
    draftEmpty: "Not enough samples (need 3)", draftEditText: "What to remember (the samples are reference only — rewrite as conclusions)", draftEditPlaceholder: "Write the conclusions to keep…", draftPending: "Pending draft", noDraft: "No pending draft",
    source: "Source session", rev: "rev", edit: "Edit", cancel: "Cancel", saveEntry: "Save entry", confirmDel: "Delete this memory? The same id cannot be revived.",
    confirmShare: "Copy this private entry into the global MEMORY.md? Other agents can read it once shared.",
    globalTitle: "Global shared copies", globalScope: "MEMORY.md · readable by every agent · a separate file from the private entries above",
    globalEmpty: "This agent has no copies in the global memory", globalFailed: "Failed to load global copies",
    globalOriginAlive: "Private original is still listed above", globalOriginDeleted: "Private original was deleted; only this global copy remains",
  },
} as const;

type State = "loading" | "ready" | "failed";

/** 全局 MEMORY.md 里由 ``share_to_global`` 写入的一段：标记行 + 正文，直到下一个标记行。 */
export type SharedCopy = { agentId: string; entryId: string; revision: number; text: string };

const SHARED_MARKER = /<!-- shared from agent:(\S+) entry:(\S+) rev:(\d+) -->/g;

/** 从全局 MEMORY.md 原文里解析「本智能体分享出去的副本」。
 *  只读既有 GET /api/memory 的 content，按 runtime 写入的标记行归属——不新增路由。 */
export function parseSharedCopies(content: string, agentId: string): SharedCopy[] {
  const out: SharedCopy[] = [];
  const marks: { agent: string; entry: string; rev: number; start: number; end: number }[] = [];
  for (const m of content.matchAll(SHARED_MARKER)) {
    marks.push({ agent: m[1], entry: m[2], rev: Number(m[3]), start: m.index ?? 0, end: (m.index ?? 0) + m[0].length });
  }
  marks.forEach((mk, i) => {
    if (mk.agent !== agentId) return;
    const stop = i + 1 < marks.length ? marks[i + 1].start : content.length;
    const text = content.slice(mk.end, stop).trim();
    if (!out.some((c) => c.entryId === mk.entry)) out.push({ agentId: mk.agent, entryId: mk.entry, revision: mk.rev, text });
  });
  return out;
}

export default function AgentMemoryPanel({ agentId }: AgentMemoryPanelProps) {
  const zh = useLocale() !== "en";
  const t = STR[zh ? "zh" : "en"];
  const [state, setState] = useState<State>("loading");
  const [revision, setRevision] = useState(0);
  const [entries, setEntries] = useState<MemoryEntry[]>([]);
  const [sharedCopies, setSharedCopies] = useState<SharedCopy[] | null>(null);
  const [poolEntries, setPoolEntries] = useState(0);
  const [policy, setPolicy] = useState<MemoryPolicy | null>(null);
  const [policyDirty, setPolicyDirty] = useState(false);
  const [drafts, setDrafts] = useState<AgentDraft[]>([]);
  const [draft, setDraft] = useState<DraftCall | null>(null);
  const [newText, setNewText] = useState("");
  const [draftText, setDraftText] = useState("");
  const [editing, setEditing] = useState<{ id: string; text: string; revision: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: "status" | "alert"; text: string } | null>(null);
  const lastAction = useRef<HTMLElement | null>(null);
  /** P1 面板刷新钩子：条目列表每刷新一次 +1（编辑/置顶/删除后状态计数同步） */
  const [refreshKey, setRefreshKey] = useState(0);

  useEffect(() => {
    let live = true;
    void (async () => {
      try {
        const [list, ds, agent] = await Promise.all([listAgentMemories(agentId), listAgentDrafts(agentId), getAgentWithPolicy(agentId)]);
        if (!live) return;
        setEntries(list.entries); setPoolEntries(list.pool_entries ?? 0); setRevision(list.revision);
        setDrafts(ds.drafts ?? []); setPolicy(normalizePolicy(agent.memory_policy)); setPolicyDirty(false); setState("ready");
        // 全局副本与私有清单分开落地：全局读取失败只让副本区标「读取失败」。
        getMemory()
          .then((g) => { if (live) setSharedCopies(parseSharedCopies(typeof g.content === "string" ? g.content : "", agentId)); })
          .catch(() => { if (live) setSharedCopies(null); });
      } catch { if (live) setState("failed"); }
    })();
    return () => { live = false; };
  }, [agentId]);

  const run = async (fn: () => Promise<void>, okText?: string) => {
    setBusy(true);
    try {
      await fn();
      if (okText) setNotice({ kind: "status", text: okText });
    } catch (err) {
      const e = err as { status?: number; code?: string };
      if (e.status === 409 && e.code === "revision_conflict") {
        // 版本冲突：退出编辑态并以服务端最新版本为准（陈旧草稿不得覆盖、也不残留）。
        setNotice({ kind: "alert", text: t.conflict });
        setEditing(null);
        try { await refreshList(); } catch { setState("failed"); }
      } else if (e.status === 409) {
        setNotice({ kind: "alert", text: t.draftChanged });
        try { await refreshList(); } catch { setState("failed"); }
      } else {
        setNotice({ kind: "alert", text: (err as Error).message || t.failed });
      }
    } finally {
      setBusy(false);
      lastAction.current?.focus();
    }
  };

  // 全局副本与私有清单分开拉：全局读取失败不能拖垮私有清单（只是副本区标「读取失败」）。
  const refreshShared = async () => {
    try {
      const g = await getMemory();
      setSharedCopies(parseSharedCopies(typeof g.content === "string" ? g.content : "", agentId));
    } catch {
      setSharedCopies(null);
    }
  };

  const refreshList = async () => {
    const [list, ds] = await Promise.all([listAgentMemories(agentId), listAgentDrafts(agentId), refreshShared()]);
    setEntries(list.entries); setPoolEntries(list.pool_entries ?? 0); setRevision(list.revision); setDrafts(ds.drafts ?? []);
    setRefreshKey((k) => k + 1);
  };

  const pending = drafts.find((d) => d.status === "pending") ?? null;
  const lang = langOf(useLocale());
  const onP1Changed = () => { void refreshList().catch(() => setState("failed")); };
  const onP1Error = (err: unknown) => setNotice({ kind: "alert", text: errorText(err, lang) });

  const label = "text-xs text-muted";
  const btn = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2 disabled:opacity-50";
  const btnDanger = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-danger hover:bg-card2 disabled:opacity-50";
  const input = "w-full rounded border border-line2 bg-card2 px-2 py-1 text-sm text-txt disabled:opacity-50";
  const check = "h-4 w-4 rounded border-line2 accent-primary";

  return (
    <section aria-label={t.title} data-testid="agent-memory-panel" data-agent-id={agentId} className="mt-4 space-y-5">
      {state === "loading" && <p role="status" className={label}>{t.loading}</p>}
      {state === "failed" && (
        <div role="alert" className="flex items-center gap-3 text-xs text-danger">
          <span>{t.failed}</span>
          <button type="button" className={btn} onClick={() => window.location.reload()} aria-label={t.retry}>{t.retry}</button>
        </div>
      )}
      {notice && state === "ready" && (
        <p role={notice.kind} className={notice.kind === "alert" ? "text-xs text-danger" : "text-xs text-txt"}>{notice.text}</p>
      )}
      {state === "ready" && policy && (
        <>
          <fieldset className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-policy">
            <legend className="px-1 font-semibold text-txt">{t.title}</legend>
            <div className="grid gap-3 text-sm text-txt sm:grid-cols-2">
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-read-private" className={check} checked={policy.read_private}
                onChange={(e) => { setPolicy({ ...policy, read_private: e.target.checked }); setPolicyDirty(true); }} />{t.read_private}</label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-read-global" className={check} checked={policy.read_global}
                onChange={(e) => { setPolicy({ ...policy, read_global: e.target.checked }); setPolicyDirty(true); }} />{t.read_global}</label>
              <label className="flex flex-col gap-1">
                <span>{t.capture}</span>
                <select data-testid="mem-capture" className={input} value={policy.capture}
                  onChange={(e) => { setPolicy({ ...policy, capture: e.target.value as MemoryPolicy["capture"] }); setPolicyDirty(true); }}>
                  <option value="auto">{t.captureAuto}</option>
                  <option value="auto-save">{t.captureAutoSave}</option>
                  <option value="review">{t.captureReview}</option>
                  <option value="off">{t.captureOff}</option>
                </select>
              </label>
              <label className="flex flex-col gap-1">
                <span>{t.write_target}</span>
                <select data-testid="mem-write-target" className={input} value={policy.write_target}
                  onChange={(e) => { setPolicy({ ...policy, write_target: e.target.value as MemoryPolicy["write_target"] }); setPolicyDirty(true); }}>
                  <option value="agent">{t.writeAgent}</option>
                  <option value="review">{t.writeReview}</option>
                </select>
              </label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-team-private" className={check} checked={policy.team_private}
                onChange={(e) => { setPolicy({ ...policy, team_private: e.target.checked }); setPolicyDirty(true); }} />{t.team_private}</label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-hindsight-write" className={check} checked={policy.hindsight_write}
                onChange={(e) => { setPolicy({ ...policy, hindsight_write: e.target.checked }); setPolicyDirty(true); }} />{t.hindsight_write}</label>
            </div>
            {policyWarnings(policy, zh).map((w) => <p key={w} className="mt-2 text-xs text-muted">{w}</p>)}
            <button type="button" data-testid="mem-policy-save" className={`${btn} mt-3`} disabled={busy || !policyDirty}
              onClick={() => void run(async () => { await saveMemoryPolicy(agentId, policy); setPolicyDirty(false); }, t.saved)}>
              {t.save}
            </button>
          </fieldset>

          <div className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-entries">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold text-txt">{t.entries}</h3>
              <span data-testid="mem-entry-count" className={label}>{entries.length}</span>
            </div>
            <p className={`${label} mt-0.5`} data-testid="mem-private-scope">{t.privateScope}</p>
            <form className="mt-3 flex gap-2" onSubmit={(e) => { e.preventDefault(); const text = newText.trim(); if (!text) return;
              void run(async () => { await createAgentMemory(agentId, text); setNewText(""); await refreshList(); }); }}>
              <input data-testid="mem-new" aria-label={t.newText} className={input} value={newText} maxLength={4000} disabled={busy}
                placeholder={t.newText} onChange={(e) => setNewText(e.target.value)} />
              <button type="submit" className={btn} disabled={busy || !newText.trim()}><Plus size={14} aria-hidden />{t.add}</button>
            </form>
            {entries.length === 0 ? <p className={`${label} mt-3`}>{t.empty}</p> : (
              <ul className="mt-3 divide-y divide-line">
                {entries.map((en) => (
                  <li key={en.id} data-testid="mem-entry" data-entry-id={en.id} className="py-2 text-sm text-txt">
                    {editing?.id === en.id ? (
                      <form className="flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); if (!editing.text.trim()) return;
                        void run(async () => { await updateAgentMemory(agentId, en.id, { text: editing.text }, editing.revision); setEditing(null); await refreshList(); }); }}>
                        <textarea data-testid="mem-edit" aria-label={t.newText} className={input} rows={3} maxLength={4000} value={editing.text} onChange={(e) => setEditing({ ...editing, text: e.target.value })} />
                        <div className="flex gap-2">
                          <button type="submit" data-testid="mem-edit-save" className={btn} disabled={busy || !editing.text.trim()}>{t.saveEntry}</button>
                          <button type="button" data-testid="mem-edit-cancel" className={btn} onClick={() => setEditing(null)} aria-label={t.cancel}>✕</button>
                        </div>
                      </form>
                    ) : (
                      <div className="flex flex-wrap items-start gap-2">
                        <div className="min-w-0 flex-1">
                          <p className="whitespace-pre-wrap break-words">{en.text}</p>
                          <p className={`${label} mt-1`}>
                            {en.pinned && <span className="mr-2">📌 {t.pinned}</span>}
                            {en.legacy && <span className="mr-2">⎘ {t.legacy}</span>}
                            <span className="mr-2">{t.rev} {en.revision}</span>
                            {en.source_session && <span className="mr-2 font-mono">{t.source}: {en.source_session}</span>}
                          </p>
                          {/* P1：有效状态 / 类别 / 不生效原因 / 归档恢复 / 来源回源（契约 §7） */}
                          <EntryP1Meta agentId={agentId} entry={en} lang={lang} busy={busy} onChanged={onP1Changed} onError={onP1Error} />
                        </div>
                        <div className="flex flex-wrap gap-1">
                          <button type="button" className={btn} disabled={busy || en.legacy} onClick={() => setEditing({ id: en.id, text: en.text, revision: en.revision })}>{t.edit}</button>
                          {en.legacy ? (
                            <button type="button" className={btn} disabled={busy} onClick={() => void run(async () => { await importAgentMemory(agentId, en.id); await refreshList(); })}><Upload size={14} aria-hidden />{t.importIt}</button>
                          ) : (
                            <>
                              <button type="button" className={btn} disabled={busy} onClick={() => { if (!window.confirm(t.confirmShare)) return;
                                void run(async () => { await shareAgentMemory(agentId, en.id, en.revision); await refreshShared(); }, t.shared); }}><Share2 size={14} aria-hidden />{t.share}</button>
                              <button type="button" className={btn} aria-pressed={en.pinned} disabled={busy}
                                onClick={() => void run(async () => { await updateAgentMemory(agentId, en.id, { pinned: !en.pinned }, en.revision); await refreshList(); })}>{t.pinned}</button>
                            </>
                          )}
                          <button type="button" className={btnDanger} disabled={busy} onClick={() => { if (!window.confirm(t.confirmDel)) return;
                            void run(async () => { await deleteAgentMemory(agentId, en.id, en.revision); }, t.deleted).then(refreshList); }}><Trash2 size={14} aria-hidden />{t.del}</button>
                        </div>
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>

          {/* P06-02 分区：私有原件在上一张卡，这里是它们在全局 MEMORY.md 里的副本。
              只读本页已有的全局记忆接口，按分享时写入的标记行归属到本智能体。 */}
          <div className="rounded-xl border border-dashed border-line bg-card p-4" data-testid="agent-memory-global">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold text-txt">{t.globalTitle}</h3>
              <span data-testid="mem-global-count" className={label}>{sharedCopies ? sharedCopies.length : "…"}</span>
            </div>
            <p className={`${label} mt-0.5`} data-testid="mem-global-scope">{t.globalScope}</p>
            {sharedCopies === null ? (
              <p role="status" className={`${label} mt-3`} data-testid="mem-global-failed">{t.globalFailed}</p>
            ) : sharedCopies.length === 0 ? (
              <p className={`${label} mt-3`} data-testid="mem-global-empty">{t.globalEmpty}</p>
            ) : (
              <ul className="mt-3 divide-y divide-line" data-testid="mem-global-list">
                {sharedCopies.map((c) => {
                  const origin = entries.some((en) => en.id === c.entryId);
                  return (
                    <li key={c.entryId} data-testid="mem-global-copy" data-entry-id={c.entryId} data-origin={origin ? "alive" : "deleted"}
                      className="py-2 text-sm text-txt">
                      <p className="whitespace-pre-wrap break-words">{c.text}</p>
                      <p className={`${label} mt-1`}>
                        <span className="mr-2">{t.rev} {c.revision}</span>
                        <span className="font-mono">{c.entryId}</span>
                        <span className={`ml-2 ${origin ? "" : "text-amber-700 dark:text-amber-400"}`} data-testid="mem-global-origin">
                          {origin ? t.globalOriginAlive : t.globalOriginDeleted}
                        </span>
                      </p>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          {/* P1（docs/memory-p1/contract.md）：状态卡 / 提案审核 / 变更记录 / 历史多选提炼 / 自动策略。
              旧功能（边界 / 条目 / 草稿）原样保留；P1 面板自行加载，刷新由 refreshKey 与 memory.changed 驱动。 */}
          <MemoryP1Panel agentId={agentId} refreshKey={refreshKey} onWritten={() => { void refreshList(); }}
            onPolicyChanged={() => { void getAgentWithPolicy(agentId).then((a) => setPolicy(normalizePolicy(a.memory_policy))).catch(() => undefined); }} />

          <div className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-review">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold text-txt">{t.manualReview}</h3>
              <span className={label}>{t.pool}: {poolEntries}</span>
              <button type="button" data-testid="mem-draft-build" className={`${btn} ml-auto`} disabled={busy || !!pending || poolEntries < 3}
                onClick={() => void run(async () => {
                  const r = await buildAgentDraft(agentId);
                  if (r.draft_exists || r.draft) setDraft(r);
                  else setNotice({ kind: "status", text: `${t.draftEmpty} (${r.pool_entries ?? 0})` });
                  await refreshList();
                })}>{t.build}</button>
            </div>
            <p className={`${label} mt-1`} data-testid="mem-manual-review-note">{t.manualReviewNote}</p>
            {pending ? (
              <div className="mt-3" data-testid="mem-draft-pending">
                <p className={`${label}`}>{t.draftPending} · {pending.chars} · {pending.pool_entries}</p>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded border border-line bg-card2 p-2 font-mono text-xs text-txt">{pending.text}</pre>
                <label className="mt-2 flex flex-col gap-1">
                  <span>{t.draftEditText}</span>
                  <textarea data-testid="mem-draft-text" aria-label={t.draftEditText} className={input} rows={3} maxLength={4000}
                    disabled={busy} placeholder={t.draftEditPlaceholder} value={draftText} onChange={(e) => setDraftText(e.target.value)} />
                </label>
                <div className="mt-2 flex gap-2">
                  <button type="button" data-testid="mem-draft-accept" className={btn} disabled={busy || !draftText.trim()}
                    onClick={() => { const content = draftText.trim(); void run(async () => { await acceptAgentDraft(agentId, pending.id, content); setDraftText(""); }, t.accepted).then(() => refreshList().catch(() => setState("failed"))); }}>{t.accept}</button>
                  <button type="button" data-testid="mem-draft-reject" className={btn} disabled={busy}
                    onClick={() => void run(async () => { await rejectAgentDraft(agentId, pending.id); }, t.rejected).then(() => refreshList().catch(() => setState("failed")))}>{t.reject}</button>
                </div>
              </div>
            ) : <p className={`${label} mt-3`}>{t.noDraft}</p>}
          </div>
        </>
      )}
    </section>
  );
}
