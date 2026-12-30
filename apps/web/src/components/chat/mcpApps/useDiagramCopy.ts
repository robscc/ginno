import { useCallback, useEffect, useRef, useState } from "react";
import { listFiles } from "@/lib/api/workspace";
import { diagramFile } from "./diagramReference";
import { isLocalDiagram, type McpAppTarget } from "./workspace";

export function useDiagramCopy(target?: McpAppTarget, project?: string) {
  const id = target && isLocalDiagram(target) ? target.instanceId : undefined;
  const sid = target?.sessionId;
  const key = JSON.stringify([project, sid, id]);
  const [result, setResult] = useState<{ key: string; file: ReturnType<typeof diagramFile> }>();
  const file = result?.key === key ? result.file : undefined;
  const [loaded, setLoaded] = useState<{ key: string; mtime: number; pages: number }>();
  const sequence = useRef(0);
  const invalidate = useCallback(() => { sequence.current++; }, []);
  const check = useCallback(async () => {
    if (!sid || !id) return false;
    const request = ++sequence.current;
    const next = await listFiles(project, sid).then(files => diagramFile(files, sid, id)).catch(() => null);
    if (request !== sequence.current) return false;
    if (!next) setLoaded(undefined);
    setResult({ key, file: next });
    return next;
  }, [sid, id, project, key]);
  useEffect(() => {
    setResult(undefined);
    setLoaded(undefined);
    if (!id) return;
    window.addEventListener("focus", check);
    return () => { invalidate(); window.removeEventListener("focus", check); };
  }, [id, check, invalidate]);
  useEffect(() => {
    if (id) void check();
  }, [id, check, target?.view?.id]);
  const fail = useCallback(() => {
    sequence.current++;
    setLoaded(undefined);
    setResult({ key, file: null });
  }, [key]);
  const ready = (pages: number) => { if (file) setLoaded({ key, mtime: file.mtime, pages }); };
  const pages = loaded?.key === key && loaded.mtime === file?.mtime ? loaded.pages : undefined;
  const invalid = file === null || (pages !== undefined && Number(target?.view?.id.slice(5)) > pages);
  return { file, check, fail, ready, invalid, blocked: !pages || invalid };
}
