"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowDown, ArrowUp, BookOpen, Maximize2, Pencil, Search, X } from "lucide-react";
import { ApiError } from "@/lib/api/agentMemory";
import { useMemoryConfirm } from "./useMemoryConfirm";
import { btn, label } from "./StatusCard";

export type Part = { id: string; title: string; text: string; editable: boolean; meta?: string };
type ReaderProps = {
  zh: boolean; title: string; hint: string; parts: Part[]; scope: "global" | "index" | "entries";
  onSave: (changes: Part[]) => Promise<void>; reload: () => void; initial?: string;
  onDirty: (dirty: boolean) => void; disabled?: boolean; editId?: string; clearEdit?: () => void;
};
const primary = "inline-flex items-center justify-center gap-1.5 rounded-lg bg-violet-600 px-3 py-2 text-xs font-medium text-white disabled:opacity-50";
const raw = "whitespace-pre-wrap [overflow-wrap:anywhere] text-sm leading-7";

export function Compare({zh, before, after, history}: {zh: boolean; before: string; after: string; history?: boolean}) {
  return <div className="my-2 grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr))]">
    {[before, after].map((value, i) => <div key={i} className={`min-w-0 rounded-lg border border-line p-3 ${i ? "bg-violet/5" : "bg-card2"}`}>
      <strong className={label}>{(history ? (zh ? ["历史版本", "当前版本"] : ["Backup", "Current"]) : (zh ? ["修改前", "修改后"] : ["Before", "After"]))[i]}</strong>
      <pre className={raw}>{value || (zh ? "（空）" : "(empty)")}</pre></div>)}
  </div>;
}

function Modal({title, close, children}: {title: string; close: () => void; children: ReactNode}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return <dialog ref={dialog} aria-label={title} onCancel={e => {e.preventDefault(); close();}}
    onKeyDown={e => e.stopPropagation()}
    className="m-auto h-[94dvh] w-[96vw] max-w-none overflow-hidden rounded-2xl border border-line bg-card p-4 text-txt shadow-xl backdrop:bg-black/40">
    {children}
  </dialog>;
}

export function changedParts(original: Part[], draft: Map<string, string>, entries: boolean) {
  return original.flatMap(part => {
    if (!part.editable || !draft.has(part.id) || draft.get(part.id) === part.text) return [];
    const value = draft.get(part.id)!;
    const text = entries ? value.trim() : value;
    return text === part.text ? [] : [{...part, text}];
  });
}

// Freeze both the baselines and the save callback (including If-Match) at open time.
export function Editor({snapshot, done}: {snapshot: ReaderProps; done: () => void}) {
  const {zh, title, scope, parts, initial, onSave, onDirty, reload} = snapshot;
  const {ask,modal} = useMemoryConfirm();
  const entries = scope === "entries";
  const [draft, setDraft] = useState(() => new Map<string,string>(initial === undefined ? [] : [[parts[0].id, initial]]));
  const [compare, setCompare] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [blocked, setBlocked] = useState(false);
  const changes = changedParts(parts, draft, entries);
  const byId = new Map(changes.map(change => [change.id, change]));
  const invalid = scope === "global" ? changes.some(p => !p.text.trim())
    : entries && changes.some(p => !p.text || Array.from(p.text).length > 4000);
  const dirty = changes.length > 0;
  useEffect(() => {onDirty(dirty);}, [dirty, onDirty]);
  useEffect(() => () => onDirty(false), [onDirty]);
  const close = () => {
    if (busy) return;
    if (!dirty) return done();
    ask({label:zh ? "放弃修改" : "Discard", message:zh ? "放弃未保存的修改？" : "Discard unsaved changes?", proceed:done});
  };
  const save = async () => {
    if (!compare || !dirty || invalid || busy || blocked) return;
    setBusy(true);
    try { await onSave(changes); done(); }
    catch (e) {
      const conflict = e instanceof ApiError && (e.code === "revision_conflict" || e.code === "rollback_failed" || e.code === "inactive_entry" || e.code === "entry_not_found");
      if (conflict) {
        setBlocked(true); reload();
        setError((zh ? "内容已变化或回滚失败，已请求刷新。请复制草稿，关闭后核对最新内容。" : "Conflict or rollback failure. Refresh requested. Copy your draft and check the latest content before editing again. ") + JSON.stringify(e.cause));
      } else setError(String(e));
    } finally {setBusy(false);}
  };
  return <Modal title={title} close={close}>
    {modal}
    <div className="flex h-full flex-col gap-3 [overflow-wrap:anywhere]">
      <h3 className="font-semibold">{title} · {compare ? (zh ? "确认修改" : "Review changes") : (zh ? "编辑" : "Edit")}</h3>
      {scope === "global" && <p className="text-sm text-red-600 night:text-red-400">{zh ? "将替换整个全局 MEMORY.md，影响所有允许读取的智能体。保存时服务端会过滤内容。" : "This replaces the entire global MEMORY.md for all agents with global access. Server filtering applies."}</p>}
      <div key={String(compare)} className="min-h-0 flex-1 space-y-4 overflow-y-auto px-1 py-2">
        {parts.map(part => {
          const value = draft.get(part.id) ?? part.text;
          const change = compare && byId.get(part.id);
          if (compare && !change) return null;
          return <section key={part.id}><h4 className="mb-2 text-sm font-medium">{part.title}</h4>
            {change ? <Compare zh={zh} before={part.text} after={change.text}/> : part.editable ?
              <textarea aria-label={part.title} disabled={busy} rows={entries ? 4 : 12} className="w-full rounded-lg border border-line2 bg-card2 p-3 font-mono text-sm leading-6" value={value}
                onChange={e => setDraft(new Map(draft).set(part.id, e.target.value))}/> : <pre className={raw}>{part.text}</pre>}
          </section>;
        })}
      </div>
      {error && <p role="alert" className="max-h-24 overflow-auto text-xs text-red-600 night:text-red-400">{error}</p>}
      {invalid && <p role="alert" className="text-xs text-red-600 night:text-red-400">{scope === "global" ? (zh ? "全局正文不能为空" : "Global memory cannot be blank") : zh ? "每条正文须为 1–4000 个字符" : "Each entry must contain 1–4000 characters"}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className={btn} disabled={busy} onClick={close}>{zh ? "取消" : "Cancel"}</button>
        {compare && <button type="button" className={btn} disabled={busy} onClick={() => setCompare(false)}>{zh ? "返回编辑" : "Back"}</button>}
        <button type="button" className={primary} disabled={busy || blocked || invalid || !dirty} onClick={() => compare ? void save() : setCompare(true)}>
          {compare ? scope === "global" ? (zh ? "确认替换全局原文" : "Replace global file") : (zh ? "确认保存" : "Confirm save") : (zh ? "对比修改" : "Compare")} ({changes.length})
        </button>
      </div>
    </div>
  </Modal>;
}

export function MemoryReader(props: ReaderProps) {
  const {zh, parts, title, hint, scope, disabled} = props;
  const [editor, setEditor] = useState<ReaderProps | null>(() => {
    const selected = !disabled && parts.find(p => p.editable && p.id === props.editId);
    return selected ? {...props,parts:[selected]} : null;
  });
  const [wide, setWide] = useState(false);
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const active = useRef<HTMLElement>(null);
  const {sections, count} = useMemo(() => {
    const pattern = query && new RegExp(`(${query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "giu");
    let count = 0;
    const sections = parts.map(p => {
      const start = count;
      const pieces = pattern ? p.text.split(pattern) : [p.text];
      count += (pieces.length - 1) / 2;
      return {p, start, pieces};
    });
    return {sections, count};
  }, [query, parts]);
  const index = count ? cursor % count : 0;
  useEffect(() => {active.current?.scrollIntoView({block:"center"});}, [index, query, wide, count]);
  const move = (n: number) => count && setCursor((index + count + n) % count);
  const search = zh ? "搜索正文" : "Search text";
  const edit = scope === "index" ? (zh ? "编辑手写区" : "Edit manual sections") : scope === "global" ? (zh ? "编辑全局原文" : "Edit global file") : (zh ? "编辑全文" : "Edit entries");
  const reader = <div className={`flex min-w-0 flex-col gap-2 ${wide ? "h-full" : ""}`}>
    <div className="flex flex-wrap items-center gap-2">
      <Search size={14} aria-hidden/><input type="search" aria-label={search} placeholder={search} className="min-w-0 flex-1 rounded-lg border border-line2 bg-card px-2 py-1 text-sm" value={query}
        onChange={e => {setQuery(e.target.value); setCursor(0);}} onKeyDown={e => {if (e.key === "Enter" && !e.nativeEvent.isComposing) {e.preventDefault(); move(e.shiftKey ? -1 : 1);}}}/>
      <small aria-live="polite">{count ? index + 1 : 0}/{count}</small>
      {[-1,1].map(n => <button key={n} type="button" className={btn} disabled={!count} aria-label={n < 0 ? (zh ? "上一个" : "Previous") : (zh ? "下一个" : "Next")} onClick={() => move(n)}>{n < 0 ? <ArrowUp size={14}/> : <ArrowDown size={14}/>}</button>)}
    </div>
    <div className="flex min-h-0 flex-col overflow-hidden rounded-xl border border-line bg-card [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-2 border-b border-line bg-card2 p-3 text-xs">
        <BookOpen size={15} aria-hidden/><code>{title}</code><span className={`${label} mr-auto`}>{parts.reduce((n,p) => n + Array.from(p.text).length,0)} {zh ? "字符" : "chars"}</span>
        <button type="button" className={primary} disabled={disabled || !parts.some(p => p.editable)} onClick={() => setEditor(props)}><Pencil size={14} aria-hidden/>{edit}</button>
        <button type="button" className={btn} onClick={() => setWide(!wide)}>{wide ? <X size={14}/> : <Maximize2 size={14}/>}{wide ? (zh ? "退出全屏" : "Exit") : (zh ? "全屏" : "Full screen")}</button>
      </div>
      <div role="region" aria-label={title} tabIndex={0} className={`divide-y divide-line overflow-auto overscroll-contain ${wide ? "flex-1" : "max-h-[clamp(220px,48vh,660px)] min-h-[155px]"}`}>
        {!parts.length && <p className="p-5 text-sm text-muted">{zh ? "暂无私有条目" : "No private entries"}</p>}
        {sections.map(({p, start, pieces}, i) => <section key={p.id} className={`px-[clamp(14px,3vw,35px)] py-[18px] ${p.editable ? "" : "bg-card2/60"}`}>
          <h4 className="mb-2 flex flex-wrap items-center gap-2 text-sm font-semibold"><span className="font-mono text-xs text-violet-600 night:text-violet-400">{String(i+1).padStart(2,"0")}</span>{p.title}
            {!p.editable && <span className={label}>{zh ? "只读" : "Read only"}</span>}
            {p.editable && scope === "entries" && <button type="button" className="ml-auto text-violet" disabled={disabled} onClick={() => setEditor({...props, parts:[p]})}>{zh ? "编辑此条" : "Edit entry"}</button>}
          </h4>
          <pre className={`${raw} ${scope === "entries" ? "font-sans" : "font-mono"}`}>{pieces.map((v,j) => {
            if (!(j % 2)) return v;
            const selected = start + (j-1)/2 === index;
            return <mark key={j} ref={selected ? active : null} className={selected ? "rounded-sm bg-amber-400 text-black outline outline-1 outline-amber-700" : "rounded-sm bg-amber-200 text-black"}>{v}</mark>;
          })}</pre>
          {p.meta && <small className="mt-2 block text-[11px] text-muted">{p.meta}</small>}
        </section>)}
      </div>
      <p className={`${label} border-t border-line p-3`}>{hint}</p>
    </div>
  </div>;
  return <>{wide ? <Modal title={title} close={() => setWide(false)}>{reader}</Modal> : reader}
    {editor && <Editor snapshot={editor} done={() => {setEditor(null); props.clearEdit?.();}}/>}</>;
}
