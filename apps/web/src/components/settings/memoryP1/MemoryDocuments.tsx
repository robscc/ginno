"use client";
import { useEffect, useState } from "react";
import { previewMemory, readGlobal, readIndex, readVersion, writeGlobal, writeIndex,
  type DocumentText, type GlobalMemory, type MemoryIndex, type MemoryPreview } from "@/lib/api/agentMemory";
import { Compare, MemoryReader, Editor } from "./MemoryReader";
import { btn, label } from "./StatusCard";

type Options = { readOnly?: boolean; agentId: string; zh: boolean; onDirty: (value: boolean) => void; reload: () => void; refreshKey: number };
function useRead<T>(load: (id:string) => Promise<T>, id: string, refresh: number) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    setError("");
    load(id).then(r => {if (live) setData(r);}, e => {if (live) setError(String(e));});
    return () => {live = false;};
  }, [refresh, load, id]);
  return {data, setData, error};
}
function Status({error, zh, loading}: {error: string; zh: boolean; loading: boolean}) {
  return error ? <p role="alert" className="text-sm text-red-600 night:text-red-400">{zh ? "读取失败，请刷新" : "Read failed. Refresh to retry"} · {error}</p> : loading ? <p role="status">{zh ? "加载中…" : "Loading…"}</p> : null;
}
export function IndexView({agentId, zh, readOnly, onDirty, reload, refreshKey}: Options) {
  const {data, error, setData} = useRead<MemoryIndex>(readIndex, agentId, refreshKey);
  if (!data) return <Status error={error} zh={zh} loading/>;
  const {before, generated, after, editable} = data;
  return <><Status error={error} zh={zh} loading={false}/>
    <MemoryReader zh={zh} scope="index" title={`agents/${agentId}/MEMORY.md`} onDirty={onDirty} reload={reload} disabled={readOnly || !!error}
      hint={editable ? (zh ? "自动索引随条目更新，仅手写区可编辑。" : "Only manual sections are editable. The index follows entry updates.") : (zh ? "标记异常，整个索引只读。" : "Invalid markers. Index is read-only.")}
      parts={editable ? [{id:"before", title:zh ? "手写区 · 前段" : "Manual · before", text:before, editable}, ...(generated ? [
        {id:"generated", title:zh ? "自动索引" : "Generated index", text:generated, editable:false},
        {id:"after", title:zh ? "手写区 · 后段" : "Manual · after", text:after, editable}] : [])] : [{id:"raw", title:"MEMORY.md", text:data.content, editable:false}]}
      onSave={async changes => {
        setData(await writeIndex(agentId, data.revision, changes.find(c => c.id === "before")?.text ?? before, changes.find(c => c.id === "after")?.text ?? after));
        reload();
      }}/></>;
}

/** A marker has no closing delimiter. Never attribute following handwritten text to a private entry. */
export function sharedMarkers(content: string, agentId: string) {
  return Array.from(content.matchAll(/^<!-- shared from agent:(\S+) entry:(\S+) rev:(\d+) -->\r?$/gm))
    .filter(m => m[1] === agentId).map(m => ({entryId:m[2], revision:Number(m[3])}));
}
export function GlobalView({agentId, zh, readOnly, onDirty, reload, refreshKey, view}: Options & {view: "raw" | "versions" | "shares"}) {
  const {data, error, setData} = useRead<GlobalMemory>(readGlobal, agentId, refreshKey);
  const [old, setOld] = useState<(DocumentText & {id: string})>();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const [editor, setEditor] = useState<Parameters<typeof Editor>[0]["snapshot"]>();
  const [filtered, setFiltered] = useState(false);
  if (!data) return <Status error={error} zh={zh} loading/>;
  const title = zh ? "全局 MEMORY.md" : "Global MEMORY.md";
  const stale = old && old.revision !== data.revision;
  const options = {zh, onDirty, reload, title, scope:"global" as const, disabled: readOnly || !!error,
    hint:zh ? "所有允许读取全局记忆的智能体共用此文件。修改私有条目不会同步到这里。" : "Shared by agents allowed to read global memory. Private edits do not sync here.",
    parts:[{id:"global", title:zh ? "全局共享文档" : "Global document", text:data.content, editable:true}],
    onSave:async ([change]: {text:string}[]) => {
      const saved = await writeGlobal(data.revision, change.text);
      setFiltered(saved.content !== change.text);
      setData({...saved, versions:[]}); setOld(undefined); reload();
    }};
  const markers = sharedMarkers(data.content, agentId);
  return <section className="space-y-3 text-sm [overflow-wrap:anywhere]" data-testid="agent-memory-global">
    <Status error={error} zh={zh} loading={false}/>
    {filtered && <p role="status">{zh ? "服务端已过滤正文，请核对保存后的原文。" : "Server filtering changed the text. Check the saved file."}</p>}
    {view === "raw" && <MemoryReader {...options}/>}
    {view === "shares" && <><p className={label}>{zh ? "下列标记来自现行全局文件，仅列本智能体。标记可被手动修改，无法确定副本正文边界。另列的分享事件来自变更记录。" : "Current file markers for this agent can be edited and do not delimit copies. Share events are listed separately from the change log."}</p>
      {!markers.length && <p>{zh ? "暂无分享标记" : "No share markers"}</p>}
      {markers.map((m,i) => <div key={i} className="rounded-lg border border-line p-3">{agentId} · {m.entryId} · v{m.revision}</div>)}</>}
    {view === "versions" && <>
      {!data.versions.length && <p>{zh ? "暂无全局备份" : "No global backups"}</p>}
      {failure && <p role="alert" className="text-red-600 night:text-red-400">{failure}</p>}
      {data.versions.map(v => <article key={v.id} className="rounded-xl border border-line p-3">
        <div className="flex flex-wrap items-center gap-2"><span className="mr-auto">{new Date(v.at*1000).toLocaleString()} · {v.bytes} B</span>
          <button type="button" className={btn} disabled={busy} onClick={async () => {
            setBusy(true); setFailure(""); setOld(undefined);
            try { const r = await readVersion(v.id); if (r.id === v.id) setOld(r); }
            catch (e) {setFailure(String(e));} finally {setBusy(false);}
          }}>{zh ? "对比当前版本" : "Compare with current"}</button></div>
        {old?.id === v.id && <><Compare history zh={zh} before={old.content} after={data.content}/>
          {stale && <p role="alert">{zh ? "当前文件已变化，请刷新后重新核对。" : "Current file changed. Refresh and compare again."}</p>}
          <button type="button" className={btn} disabled={readOnly || !!stale || !!error} onClick={() => setEditor({...options, initial:old.content})}>{zh ? "用旧版起草" : "Draft from backup"}</button></>}
      </article>)}
    </>}
    {editor && !readOnly && <Editor snapshot={editor} done={() => setEditor(undefined)}/>}
  </section>;
}
export function PreviewView({agentId, zh, refreshKey}: Pick<Options,"agentId" | "zh" | "refreshKey">) {
  const {data, error} = useRead<MemoryPreview>(previewMemory, agentId, refreshKey);
  const yes = zh ? "是" : "Yes", no = zh ? "否" : "No";
  return <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
    <p className="rounded-lg bg-violet/10 p-3">{zh ? "按已保存的配置模拟原生个人会话，不读取真实请求，也不调用模型。初筛入选条目可能再次截断，以渲染文本为准。" : "Simulation of a native personal chat using saved settings. No live request or model call. Initial selections can be truncated again. Check the rendered text."}</p>
    <Status error={error} zh={zh} loading={!data}/>
    {data && !error && <><p>{data.mode} · {zh ? "私有" : "Private"} {data.read_private ? yes : no} · {zh ? "全局" : "Global"} {data.read_global ? yes : no} · {zh ? "预算" : "Budget"} {data.budget} · {zh ? "截断" : "Truncated"} {data.truncated ? yes : no}</p>
      <pre className="max-h-[50vh] overflow-auto whitespace-pre-wrap rounded-lg border border-line p-4" tabIndex={0}>{data.text || (zh ? "（空）" : "(empty)")}</pre>
      <p>{zh ? "初筛入选" : "Initially selected"} · {data.selected_ids.join(", ") || "—"}</p>
      <h4>{zh ? "跳过及原因" : "Skipped and reasons"} ({data.skipped.length})</h4>
      {data.skipped.map((s,i) => <p key={i}>{s.entry_id ?? s.scope} · {s.reason}</p>)}</>}
  </div>;
}
