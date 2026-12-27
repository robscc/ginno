"use client";
import { useEffect, useState } from "react";
import { previewMemory, readGlobal, readIndex, readVersion, writeGlobal, writeIndex,
  type DocumentText, type GlobalMemory, type MemoryIndex, type MemoryPreview } from "@/lib/api/agentMemory";
import { Compare, MemoryReader, Editor, readerText } from "./MemoryReader";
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
  const t = readerText(zh);
  return error ? <p role="alert" className="text-sm text-red-600 night:text-red-400">{t.readFailed} · {error}</p> : loading ? <p role="status">{t.panelLoading}</p> : null;
}
export function IndexView({agentId, zh, readOnly, onDirty, reload, refreshKey}: Options) {
  const t = readerText(zh);
  const {data, error, setData} = useRead<MemoryIndex>(readIndex, agentId, refreshKey);
  if (!data) return <Status error={error} zh={zh} loading/>;
  const {before, generated, after, editable} = data;
  return <><Status error={error} zh={zh} loading={false}/>
    <MemoryReader zh={zh} scope="index" title={`agents/${agentId}/MEMORY.md`} onDirty={onDirty} reload={reload} disabled={readOnly || !!error}
      hint={editable ? t.manualHint : t.invalidMarkers}
      parts={editable ? [{id:"before", title:t.manualBefore, text:before, editable}, ...(generated ? [
        {id:"generated", title:t.generatedIndex, text:generated, editable:false},
        {id:"after", title:t.manualAfter, text:after, editable}] : [])] : [{id:"raw", title:"MEMORY.md", text:data.content, editable:false}]}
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
export function GlobalView({agentId, zh, readOnly, onDirty, reload, refreshKey, view, privateEntries}: Options & {
  view: "raw" | "versions" | "shares";
  privateEntries: ReadonlyArray<{id: string}>;
}) {
  const t = readerText(zh);
  const {data, error, setData} = useRead<GlobalMemory>(readGlobal, agentId, refreshKey);
  const [old, setOld] = useState<(DocumentText & {id: string})>();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const [editor, setEditor] = useState<Parameters<typeof Editor>[0]["snapshot"]>();
  const [filtered, setFiltered] = useState(false);
  if (!data) return <Status error={error} zh={zh} loading/>;
  const title = t.globalTitle;
  const stale = old && old.revision !== data.revision;
  const options = {zh, onDirty, reload, title, scope:"global" as const, disabled: readOnly || !!error,
    hint:t.globalHint,
    parts:[{id:"global", title:t.globalDocument, text:data.content, editable:true}],
    onSave:async ([change]: {text:string}[]) => {
      const saved = await writeGlobal(data.revision, change.text);
      setFiltered(saved.content !== change.text);
      setData({...saved, versions:[]}); setOld(undefined); reload();
    }};
  const markers = sharedMarkers(data.content, agentId);
  // Match only IDs in this agent's loaded list. Markers can be hand-edited.
  const privateIds = new Set(view === "shares" ? privateEntries.map(e => e.id) : []);
  return <section className="space-y-3 text-sm [overflow-wrap:anywhere]" data-testid="agent-memory-global">
    <Status error={error} zh={zh} loading={false}/>
    {filtered && <p role="status">{t.filtered}</p>}
    {view === "raw" && <MemoryReader {...options}/>}
    {view === "shares" && <>
      <p className={label} data-testid="mem-global-scope">{t.markersHint}</p>
      {!markers.length && <p>{t.noMarkers}</p>}
      {markers.map((m, i) => (
        <div key={i} data-testid="mem-share-marker" data-entry-id={m.entryId} className="rounded-lg border border-line p-3">
          <p>{agentId} · {m.entryId} · v{m.revision}</p>
          <p className="text-body text-muted">{privateIds.has(m.entryId) ? t.privateMatch : t.privateMissing}</p>
        </div>
      ))}
    </>}
    {view === "versions" && <>
      {!data.versions.length && <p>{t.noBackups}</p>}
      {failure && <p role="alert" className="text-red-600 night:text-red-400">{failure}</p>}
      {data.versions.map(v => <article key={v.id} className="rounded-xl border border-line p-3">
        <div className="flex flex-wrap items-center gap-2"><span className="mr-auto">{new Date(v.at*1000).toLocaleString()} · {v.bytes} B</span>
          <button type="button" className={btn} disabled={busy} onClick={async () => {
            setBusy(true); setFailure(""); setOld(undefined);
            try { const r = await readVersion(v.id); if (r.id === v.id) setOld(r); }
            catch (e) {setFailure(String(e));} finally {setBusy(false);}
          }}>{t.compareCurrent}</button></div>
        {old?.id === v.id && <><Compare history t={t} before={old.content} after={data.content}/>
          {stale && <p role="alert">{t.stale}</p>}
          <button type="button" className={btn} disabled={readOnly || !!stale || !!error} onClick={() => setEditor({...options, initial:old.content})}>{t.draftBackup}</button></>}
      </article>)}
    </>}
    {editor && !readOnly && <Editor snapshot={editor} done={() => setEditor(undefined)}/>}
  </section>;
}
export function PreviewView({agentId, zh, refreshKey}: Pick<Options,"agentId" | "zh" | "refreshKey">) {
  const t = readerText(zh);
  const {data, error} = useRead<MemoryPreview>(previewMemory, agentId, refreshKey);
  const yes = t.yes, no = t.no;
  return <div className="space-y-3 text-sm [overflow-wrap:anywhere]">
    <p className="rounded-lg bg-violet/10 p-3">{t.previewHint}</p>
    <Status error={error} zh={zh} loading={!data}/>
    {data && !error && <><p>{data.mode} · {t.private} {data.read_private ? yes : no} · {t.global} {data.read_global ? yes : no} · {t.budget} {data.budget} · {t.truncated} {data.truncated ? yes : no}</p>
      <pre className="max-h-[50vh] overflow-auto whitespace-pre-wrap rounded-lg border border-line p-4" tabIndex={0}>{data.text || t.empty}</pre>
      <p>{t.selected} · {data.selected_ids.join(", ") || "—"}</p>
      <h4>{t.skipped} ({data.skipped.length})</h4>
      {data.skipped.map((s,i) => <p key={i}>{s.entry_id ?? s.scope} · {s.reason}</p>)}</>}
  </div>;
}
