"use client";

import { useEffect, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { Plus, Share2, Trash2, Upload } from "lucide-react";
import { GlobalView, IndexView, PreviewView } from "./memoryP1/MemoryDocuments";
import { MemoryReader } from "./memoryP1/MemoryReader";
import { useMemoryConfirm } from "./memoryP1/useMemoryConfirm";
import { MemoryNavigation, SourceButtons } from "./memoryP1/SourceButtons";
import {
  acceptAgentDraft, buildAgentDraft, createAgentMemory, deleteAgentMemory, getAgentWithPolicy,
  importAgentMemory, listAgentDrafts, allAgentMemories, editMemories, normalizePolicy, policyWarnings,
  rejectAgentDraft, saveMemoryPolicyFields, shareAgentMemory, updateAgentMemory,
  type AgentDraft, type AgentWithPolicy, type MemoryEntry, type MemoryPolicy,
} from "@/lib/api/agentMemory";
import { EntryP1Meta } from "./memoryP1/EntryP1Meta";
import MemoryP1Panel from "./memoryP1/MemoryP1Panel";
import { errorText, factStateLabel, langOf } from "@/lib/memoryP1Panel";

import type { AgentPanelProps } from "./agents/panels";
import { p1t } from "./memoryP1/strings";

export type AgentMemoryPanelProps = AgentPanelProps;

const STR = {
  zh: {
    manualReview: "手动提炼（提炼待审）", manualReviewNote: "这里的草稿只在你点「生成待审草稿」时产生，接受后才成为记忆；与后台自动保存是两条独立的路径。",
    title: "记忆边界", entries: "私有记忆", privateScope: "本智能体的私有原件 · 只在明确分享时复制到全局", review: "提炼待审",
    read_private: "读取本人私有记忆", read_global: "读取全局共享记忆", capture: "自动采集对话",
    captureAuto: "采集回合，提炼后先审核", captureAutoSave: "采集回合，提炼成功后自动存入本人私有记忆（需写入去向为「本人记忆」；不发布、不共享）",
    captureReview: "不采集回合，仅显式要求记住时进候选", captureOff: "不采集",
    write_target: "写入去向（显式保存与提炼结果）",
    writeReview: "先审：显式保存与提炼结果都只做候选，接受后才成为记忆",
    writeAgent: "本人记忆：显式保存直接写入本人私有记忆；配合「自动保存」时提炼结果不经审核",
    team_private: "团队实例可读本记忆（默认关闭：团队隔离）",
    hindsight_write: "团队实例可写 Hindsight 项目 Bank（默认关闭）",
    save: "保存边界", saved: "已保存", saveFailed: "保存被拒", conflict: "条目已被修改，请核对最新版本，未覆盖",
    newText: "新条目内容", add: "添加", pinned: "固定", legacy: "旧文件（只读）", importIt: "导入",
    share: "分享到全局", shared: "已分享到全局记忆", del: "删除", deleted: "已删除",
    empty: "暂无私有条目", loading: "加载中…", retry: "重试", failed: "读取失败",
    pool: "待提炼样本", build: "生成待审草稿", accept: "接受为本记忆", reject: "拒绝（保留样本）",
    accepted: "已接受为本记忆条目", rejected: "已拒绝，样本保留", draftChanged: "草稿基于旧版本，请重新生成",
    draftEmpty: "样本不足（至少 3 条）", draftEditText: "提炼后要记住的内容（样本原文只是参考，请改写成结论）", draftEditPlaceholder: "写下要长期保留的结论…", draftPending: "待审草稿", noDraft: "暂无待审草稿",
    source: "来源会话", rev: "版本", edit: "编辑", cancel: "取消", saveEntry: "保存条目", confirmDel: "删除这条记忆？删除后同 id 不会复活。",
    confirmShare: "把这条私有记忆复制到全局 MEMORY.md？公开后其他智能体可读。",
  },
  en: {
    manualReview: "Manual distillation (review)", manualReviewNote: "Drafts here are created only when you click \"Build draft\" and become memory after you accept; independent of background automatic saves.",
    title: "Memory boundaries", entries: "Private memory", privateScope: "Private originals · copied to global memory only on explicit share", review: "Distillation review",
    read_private: "Read this agent's private memory", read_global: "Read global shared memory", capture: "Capture turns",
    captureAuto: "Capture turns; distill → review first", captureAutoSave: "Capture turns; auto-save distilled facts to own private memory (needs write target \"own memory\"; never published or shared)",
    captureReview: "No passive capture; only explicit save requests become candidates", captureOff: "Do not capture",
    write_target: "Write target (explicit saves and distillation)",
    writeReview: "Review first: explicit saves and distilled facts stay candidates until accepted",
    writeAgent: "Own memory: explicit saves go straight into this agent's private memory; with auto-save, distilled facts skip review",
    team_private: "Team instances may read this memory (off by default: team isolation)",
    hindsight_write: "Team instances may write the Hindsight project bank (off by default)",
    save: "Save boundaries", saved: "Saved", saveFailed: "Save rejected", conflict: "Entry changed elsewhere; review the latest version, nothing overwritten",
    newText: "New entry", add: "Add", pinned: "Pinned", legacy: "Legacy file (read-only)", importIt: "Import",
    share: "Share to global", shared: "Shared to global memory", del: "Delete", deleted: "Deleted",
    empty: "No private entries yet", loading: "Loading…", retry: "Retry", failed: "Failed to load",
    pool: "Samples awaiting distillation", build: "Build review draft", accept: "Accept into memory", reject: "Reject (keep samples)",
    accepted: "Accepted as a private entry", rejected: "Rejected, samples kept", draftChanged: "Draft is based on an older revision; build it again",
    draftEmpty: "Not enough samples (need 3)", draftEditText: "What to remember (the samples are reference only — rewrite as conclusions)", draftEditPlaceholder: "Write the conclusions to keep…", draftPending: "Pending draft", noDraft: "No pending draft",
    source: "Source session", rev: "rev", edit: "Edit", cancel: "Cancel", saveEntry: "Save entry", confirmDel: "Delete this memory? The same id cannot be revived.",
    confirmShare: "Copy this private entry into the global MEMORY.md? Other agents can read it once shared.",
  },
} as const;

type State = "loading" | "ready" | "failed";

export default function AgentMemoryPanel(props: AgentMemoryPanelProps) {
  return <MemoryPanel key={props.agentId} {...props}/>;
}

function MemoryPanel({agentId, onDirtyChange, onLeave, onAgentSaved, readOnly = false}: AgentMemoryPanelProps) {
  const lang = langOf(useLocale());
  const zh = lang === "zh";
  const t = STR[zh ? "zh" : "en"];
  const [state, setState] = useState<State>("loading");
  const [revision, setRevision] = useState(0);
  const [entries, setEntries] = useState<MemoryEntry[]>([]);

  const [poolEntries, setPoolEntries] = useState(0);
  const [policy, setPolicy] = useState<MemoryPolicy | null>(null);
  const [agentRevision, setAgentRevision] = useState<number>();
  const [autoBusy, setAutoBusy] = useState(false);
  const [drafts, setDrafts] = useState<AgentDraft[]>([]);

  const [newText, setNewText] = useState("");
  const [draftText, setDraftText] = useState("");

  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ kind: "status" | "alert"; text: string } | null>(null);
  const {ask, modal} = useMemoryConfirm();
  const [page, setPage] = useState("private");
  const [editId, setEditId] = useState("");
  const [view, setView] = useState("full");
  const [globalView, setGlobalView] = useState<"raw" | "shares" | "versions">("raw");
  const [query, setQuery] = useState("");
  const [editorDirty, setEditorDirty] = useState(false);
  const [p1Dirty, setP1Dirty] = useState(false);
  const [count, setCount] = useState(0);
  const [refreshKey, setRefreshKey] = useState(0);
  const [retry, setRetry] = useState(0);
  const [draftId, setDraftId] = useState("");
  const baseline = useRef<MemoryPolicy | null>(null);
  const seq = useRef(0);
  const policyDirty = JSON.stringify(policy) !== JSON.stringify(baseline.current);
  const dirty = !!(policyDirty || editorDirty || p1Dirty || newText || draftText);
  useEffect(() => {onDirtyChange?.(dirty);}, [dirty, onDirtyChange]);
  useEffect(() => {
    let live = true;
    setState("loading");
    Promise.all([allAgentMemories(agentId), listAgentDrafts(agentId,true), getAgentWithPolicy(agentId)]).then(([list, ds, agent]) => {
      if (!live) return;
      if (agent.id !== agentId || ds.drafts.some(d => d.agent_id !== agentId)) throw new Error("Wrong agent");
      setEntries(list.entries); setPoolEntries(list.pool_entries); setRevision(list.revision);
      setDrafts(ds.drafts); setAgentRevision(agent.revision); baseline.current = normalizePolicy(agent.memory_policy);
      setPolicy(baseline.current); setState("ready");
    }).catch(() => { if (live) setState("failed"); });
    return () => {live = false;};
  }, [agentId, retry]);

  const refreshList = async () => {
    const token = ++seq.current;
    setRefreshKey(k => k+1);
    try {
      const [list, ds] = await Promise.all([allAgentMemories(agentId), listAgentDrafts(agentId,true)]);
      if (seq.current !== token) return;
      if (ds.drafts.some(d => d.agent_id !== agentId)) throw new Error("Wrong agent");
      setEntries(list.entries); setPoolEntries(list.pool_entries); setRevision(list.revision); setDrafts(ds.drafts);
    } catch (e) {
      if (seq.current === token) setNotice({kind:"alert", text:`${t.failed} · ${e}`});
    }
  };
  const reload = () => {void refreshList();};
  const run = async (fn: () => Promise<void>, okText?: string) => {
    if (busy) return;
    setBusy(true); setNotice(null);
    try {
      await fn();
      if (okText) setNotice({kind:"status", text:okText});
      await refreshList();
    } catch (err) {
      const e = err as {status?: number; code?: string};
      setNotice({kind:"alert", text:e.status === 409 && page === "policy" ? p1t(lang).policyConflict : e.code === "revision_conflict" ? t.conflict : e.code === "memory_changed" ? t.draftChanged : String(err)});
      if (e.status === 409) reload();
    } finally {setBusy(false);}
  };
  const resetPolicy = async (saved?: AgentWithPolicy) => {
    const agent = saved ?? await getAgentWithPolicy(agentId);
    if (agent.id !== agentId) throw new Error(t.failed);
    setAgentRevision(agent.revision);
    baseline.current = normalizePolicy(agent.memory_policy);
    setPolicy(baseline.current);
  };
  const policySaved = (saved?: AgentWithPolicy) => {
    onAgentSaved?.(agentId);
    return resetPolicy(saved);
  };
  const pending = drafts.find(d => d.status === "pending" && (!draftId || draftId === d.id));
  const visibleEntries = entries.filter(en => [en.id,en.text,en.source_session,en.actor].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  const docs = {agentId, zh, readOnly, onDirty:setEditorDirty, reload, refreshKey};
  const onP1Error = (err: unknown) => {setNotice({kind:"alert", text:errorText(err,lang)}); reload();};
  const pages = {private:t.entries, review:zh ? "待审核" : "Review", global:zh ? "全局记忆" : "Global memory", preview:zh ? "注入预览" : "Preview", changes:zh ? "变更记录" : "Changes", policy:t.title};
  const tabs = (values: Record<string,string>, value:string, select:(key:string) => void) => (
    <div role="group" aria-label={values === pages ? (zh ? "记忆分区" : "Memory sections") : (zh ? "记忆视图" : "Memory views")} className="flex flex-wrap gap-1 rounded-xl bg-card2 p-1">
      {Object.entries(values).map(([key,name]) => <button key={key} type="button" aria-pressed={value === key} onClick={() => select(key)}
        className="min-h-8 flex-auto rounded-lg px-2 text-xs text-muted hover:text-violet aria-pressed:bg-card aria-pressed:font-semibold aria-pressed:text-violet aria-pressed:shadow-sm">
        {name}{key === "private" ? ` · ${entries.length}` : key === "review" ? ` · ${count + drafts.length}` : ""}
      </button>)}
    </div>);

  const label = "text-xs text-muted";
  const btn = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2 disabled:opacity-50";
  const btnDanger = "inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line2 px-3 text-xs text-red-600 night:text-red-400 hover:bg-card2 disabled:opacity-50";
  const input = "w-full rounded border border-line2 bg-card2 px-2 py-1 text-sm text-txt disabled:opacity-50";
  const check = "h-4 w-4 rounded border-line2 accent-violet-600";

  return (
    <section aria-label={t.title} data-testid="agent-memory-panel" data-agent-id={agentId} className="mt-3 min-w-0 space-y-3 text-txt [overflow-wrap:anywhere]">
      {modal}
      <MemoryNavigation.Provider value={go => {
        if (onLeave) return onLeave(go);
        if (!dirty) return go();
        ask({label:zh ? "打开来源" : "Open source",message:zh ? "打开会话可能丢失未保存的修改。仍要继续？" : "Opening a session may discard unsaved changes. Continue?",proceed:go});
      }}>
      {state === "loading" && <p role="status" className={label}>{t.loading}</p>}
      {state === "failed" && (
        <div role="alert" className="flex items-center gap-3 text-xs text-red-600 night:text-red-400">
          <span>{t.failed}</span>
          <button type="button" className={btn} onClick={() => setRetry(n => n+1)} aria-label={t.retry}>{t.retry}</button>
        </div>
      )}
      {notice && state === "ready" && (
        <p role={notice.kind} className={notice.kind === "alert" ? "text-xs text-red-600 night:text-red-400" : "text-xs text-txt"}>{notice.text}</p>
      )}
      {state === "ready" && policy && (
        <>
          {tabs(pages, page, key => {setPage(key);})}
          <div className="flex flex-wrap items-center gap-2"><h2 className="mr-auto font-semibold">{pages[page as keyof typeof pages]}</h2>
            <button type="button" className={btn} disabled={busy || autoBusy} onClick={() => {
              setNotice(null);
              if (page === "policy" && !policyDirty) void run(resetPolicy);
              else reload();
            }}>{zh ? "刷新" : "Refresh"}</button></div>
          {page === "private" && tabs({list: zh ? "条目" : "Entries", full: zh ? "聚合全文" : "Full text", index: zh ? "索引原文" : "Index"},view,setView)}
          {page === "private" && view === "full" && <MemoryReader {...docs} scope="entries" editId={editId} clearEdit={() => setEditId("")} title={zh ? "私有条目全文" : "Private entries"} disabled={readOnly || busy}
            hint={zh ? "汇总全部条目，含非生效条目。待审草稿和手写索引不在其中。" : "All entries including inactive ones. Excludes pending drafts and manual index sections."}
            parts={entries.map(en => ({id:en.id, text:en.text, editable:!en.legacy && en.state === "effective",
              title:`${en.id} · v${en.revision} · ${en.legacy ? t.legacy : en.state ? factStateLabel(en.state,lang) : "—"}`, meta:[en.actor,en.source_session,en.updated && new Date(en.updated*1000).toLocaleString()].filter(Boolean).join(" · ")}))}
            onSave={async changes => {
              const revisions = new Map(entries.map(en => [en.id,en.revision]));
              await editMemories(agentId, revision, changes.map(({id,text}) => ({id,text,revision:revisions.get(id)!})));
              setNotice({kind:"status",text:t.saved}); await refreshList();
            }}/>}
          {page === "private" && view === "index" && <IndexView {...docs}/>}
          {page === "global" && <>{tabs({raw:zh ? "原文" : "Document",shares:zh ? "共享记录" : "Shares",versions:zh ? "版本" : "Versions"},globalView,k => setGlobalView(k as typeof globalView))}
            <GlobalView {...docs} view={globalView} privateEntries={entries}/></>}
          {page === "preview" && <PreviewView {...docs}/>}
          {page === "policy" && <fieldset disabled={readOnly || busy || autoBusy} className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-policy">
            <legend className="px-1 font-semibold text-txt">{t.title}</legend>
            <div className="grid gap-3 text-sm text-txt [grid-template-columns:repeat(auto-fit,minmax(min(100%,17rem),1fr))]">
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-read-private" className={check} checked={policy.read_private}
                onChange={(e) => { setPolicy({ ...policy, read_private: e.target.checked }); }} />{t.read_private}</label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-read-global" className={check} checked={policy.read_global}
                onChange={(e) => { setPolicy({ ...policy, read_global: e.target.checked }); }} />{t.read_global}</label>
              <label className="flex min-w-0 flex-col gap-1">
                <span>{t.capture}</span>
                <select data-testid="mem-capture" className={input} value={policy.capture}
                  onChange={(e) => { setPolicy({ ...policy, capture: e.target.value as MemoryPolicy["capture"] }); }}>
                  <option value="auto">{t.captureAuto}</option>
                  <option value="auto-save">{t.captureAutoSave}</option>
                  <option value="review">{t.captureReview}</option>
                  <option value="off">{t.captureOff}</option>
                </select>
              </label>
              <label className="flex min-w-0 flex-col gap-1">
                <span>{t.write_target}</span>
                <select data-testid="mem-write-target" className={input} value={policy.write_target}
                  onChange={(e) => { setPolicy({ ...policy, write_target: e.target.value as MemoryPolicy["write_target"] }); }}>
                  <option value="agent">{t.writeAgent}</option>
                  <option value="review">{t.writeReview}</option>
                </select>
              </label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-team-private" className={check} checked={policy.team_private}
                onChange={(e) => { setPolicy({ ...policy, team_private: e.target.checked }); }} />{t.team_private}</label>
              <label className="flex items-center gap-2"><input type="checkbox" data-testid="mem-hindsight-write" className={check} checked={policy.hindsight_write}
                onChange={(e) => { setPolicy({ ...policy, hindsight_write: e.target.checked }); }} />{t.hindsight_write}</label>
            </div>
            {policyWarnings(policy, zh).map((w) => <p key={w} className="mt-2 text-xs text-muted">{w}</p>)}
            <button type="button" data-testid="mem-policy-save" className={`${btn} mt-3`} disabled={readOnly || busy || !policyDirty}
              onClick={() => void run(async () => { if (agentRevision === undefined) throw new Error(t.failed);
                const patch = Object.fromEntries(Object.entries(policy).filter(([key,value]) => value !== baseline.current?.[key as keyof MemoryPolicy]));
                const saved = await saveMemoryPolicyFields(agentId, patch, agentRevision);
                await policySaved(saved); }, t.saved)}>
              {t.save}
            </button>
            <button type="button" className={`${btn} ml-2`} disabled={!policyDirty} onClick={() => void run(resetPolicy)}>{zh ? "放弃并重读" : "Discard and reload"}</button>
          </fieldset>}

          {page === "private" && view === "list" && <div className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-entries">
            <input type="search" className={input} aria-label={zh ? "搜索内容和来源" : "Search text and source"} placeholder={zh ? "搜索内容和来源" : "Search text and source"} value={query} onChange={e => setQuery(e.target.value)}/>
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold text-txt">{t.entries}</h3>
              <span data-testid="mem-entry-count" className={label}>{entries.length}</span>
            </div>
            <p className={`${label} mt-0.5`} data-testid="mem-private-scope">{t.privateScope}</p>
            <form className="mt-3 flex gap-2" onSubmit={(e) => { e.preventDefault(); const text = newText.trim(); if (readOnly || !text) return;
              void run(async () => { await createAgentMemory(agentId, text); setNewText(""); }); }}>
              <input data-testid="mem-new" aria-label={t.newText} className={input} value={newText} maxLength={4000} disabled={readOnly || busy}
                placeholder={t.newText} onChange={(e) => setNewText(e.target.value)} />
              <button type="submit" className={btn} disabled={readOnly || busy || !newText.trim()}><Plus size={14} aria-hidden />{t.add}</button>
            </form>
            {visibleEntries.length === 0 ? <p className={`${label} mt-3`}>{query ? (zh ? "没有匹配的记录" : "No matching entries") : t.empty}</p> : (
              <ul className="mt-3 space-y-3">
                {visibleEntries.map((en) => (
                  <li key={en.id} data-testid="mem-entry" data-entry-id={en.id} className="rounded-xl border border-line p-3 text-sm leading-6 text-txt">
                      <div className="flex flex-col gap-2">
                        <div className="min-w-0 flex-1">
                          <p className="whitespace-pre-wrap break-words">{en.text}</p>
                          <p className={`${label} mt-1`}>
                            {en.pinned && <span className="mr-2">📌 {t.pinned}</span>}
                            {en.legacy && <span className="mr-2">⎘ {t.legacy}</span>}
                            <span className="mr-2">{t.rev} {en.revision}</span>
                            {en.source_session && <span className="mr-2 font-mono">{t.source}: {en.source_session}</span>}
                          </p>
                          {/* P1：有效状态 / 类别 / 不生效原因 / 归档恢复 / 来源回源（契约 §7） */}
                          <EntryP1Meta agentId={agentId} entry={en} lang={lang} busy={busy || readOnly} listRevision={revision} onChanged={reload} onError={onP1Error} />
                        </div>
                        <div className="flex w-full flex-wrap gap-1 border-t border-line pt-2">
                          <button type="button" className={btn} disabled={readOnly || busy || en.legacy || en.state !== "effective"} onClick={() => {setView("full"); setEditId(en.id);}}>{t.edit}</button>
                          {en.legacy ? (
                            <button type="button" className={btn} disabled={readOnly || busy} onClick={() => void run(async () => { await importAgentMemory(agentId, en.id); })}><Upload size={14} aria-hidden />{t.importIt}</button>
                          ) : (
                            <>
                              <button type="button" className={btn} disabled={readOnly || busy} onClick={() => ask({label:t.share, message:t.confirmShare, proceed:() => void run(async () => {
                                  await shareAgentMemory(agentId, en.id, en.revision);
                                }, t.shared)})}><Share2 size={14} aria-hidden />{t.share}</button>
                              <button type="button" className={btn} aria-pressed={en.pinned} disabled={readOnly || busy}
                                onClick={() => void run(async () => { await updateAgentMemory(agentId, en.id, { pinned: !en.pinned }, en.revision); })}>{t.pinned}</button>
                            </>
                          )}
                          <button type="button" className={btnDanger} disabled={readOnly || busy || en.legacy} onClick={() => ask({label:t.del, message:t.confirmDel, proceed:() => void run(async () => {
                              await deleteAgentMemory(agentId, en.id, en.revision);
                            }, t.deleted)})}><Trash2 size={14} aria-hidden />{t.del}</button>
                        </div>
                      </div>
                  </li>
                ))}
              </ul>
            )}
          </div>}
          <MemoryP1Panel readOnly={readOnly} agentRevision={agentRevision} agentId={agentId} refreshKey={refreshKey} onWritten={reload} page={page === "global" ? globalView : page}
            onAutoBusy={setAutoBusy} onCount={setCount} onDirty={setP1Dirty} policyLocked={policyDirty || busy}
            onPolicyChanged={saved => {void run(() => policySaved(saved));}}/>
          {page === "review" && <div className="rounded-xl border border-line bg-card p-4" data-testid="agent-memory-review">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-semibold text-txt">{t.manualReview}</h3>
              <span className={label}>{t.pool}: {poolEntries}</span>
              <button type="button" data-testid="mem-draft-build" className={`${btn} ml-auto`} disabled={readOnly || busy || !!pending || poolEntries < 3}
                onClick={() => void run(async () => {
                  const r = await buildAgentDraft(agentId);
                  if (!r.ok) throw new Error(r.message || t.saveFailed);
                  if (!r.draft_exists && !r.draft) setNotice({ kind: "status", text: `${t.draftEmpty} (${r.pool_entries ?? 0})` });
                })}>{t.build}</button>
            </div>
            <p className={`${label} mt-1`} data-testid="mem-manual-review-note">{t.manualReviewNote}</p>
            {draftId && !pending && <div role="alert">{t.draftChanged}<pre className="whitespace-pre-wrap">{draftText}</pre><button type="button" className={btn} onClick={() => {setDraftId(""); setDraftText("");}}>{zh ? "放弃修改" : "Discard"}</button></div>}
            {pending ? (
              <div className="mt-3" data-testid="mem-draft-pending">
                <p className={`${label}`}>{t.draftPending} · {pending.chars} · {pending.pool_entries}</p>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded border border-line bg-card2 p-2 font-mono text-xs text-txt">{pending.text}</pre>
                <SourceButtons lang={lang} sources={(pending.sources ?? []).map(s => ({...s,turn_id:""}))}/>
                <label className="mt-2 flex flex-col gap-1">
                  <span>{t.draftEditText}</span>
                  <textarea data-testid="mem-draft-text" aria-label={t.draftEditText} className={input} rows={3} maxLength={4000}
                    disabled={readOnly || busy} placeholder={t.draftEditPlaceholder} value={draftText} onChange={(e) => {setDraftId(e.target.value ? pending.id : ""); setDraftText(e.target.value);}} />
                </label>
                <div className="mt-2 flex gap-2">
                  <button type="button" data-testid="mem-draft-accept" className={btn} disabled={readOnly || busy || !draftText.trim()}
                    onClick={() => { const content = draftText.trim(); void run(async () => { const r = await acceptAgentDraft(agentId, pending.id, content); if (!r.ok) throw new Error(r.error || t.saveFailed); setDraftId(""); setDraftText(""); }, t.accepted); }}>{t.accept}</button>
                  <button type="button" data-testid="mem-draft-reject" className={btn} disabled={readOnly || busy}
                    onClick={() => ask({label:t.reject, message:zh ? "拒绝并放弃本次草稿？" : "Reject and discard this draft?", proceed:() => void run(async () => {
                      const r = await rejectAgentDraft(agentId, pending.id);
                      if (!r.ok) throw new Error(r.error || t.saveFailed);
                      setDraftId(""); setDraftText("");
                    }, t.rejected)})}>{t.reject}</button>
                </div>
              </div>
            ) : <p className={`${label} mt-3`}>{t.noDraft}</p>}
          </div>}
        </>
      )}
      </MemoryNavigation.Provider>
    </section>
  );
}
