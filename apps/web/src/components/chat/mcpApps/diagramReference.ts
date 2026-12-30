import type { FileEntry } from "@/lib/types";
import { appKey, isLocalDiagram, type McpAppTarget } from "./workspace";

export function diagramFile(entries: FileEntry[], sid: string, id: string) {
  const file = entries.find(f => f.id === id && f.session_id === sid);
  if (!file || file.stale || !/\.(drawio|dio)$/i.test(file.name) ||
      typeof file.diagram_mtime !== "number" || !Number.isFinite(file.diagram_mtime)) return null;
  return { ...file, mtime: file.diagram_mtime };
}

export function shortCopy(id: string, targets: McpAppTarget[]) {
  let length = 6;
  while (length < id.length && targets.some(t => isLocalDiagram(t) && t.instanceId !== id &&
    t.instanceId!.startsWith(id.slice(0, length)))) length++;
  return `#${id.slice(0, length)}`;
}

export function needsDraftChoice(from: McpAppTarget | undefined, to: McpAppTarget | undefined,
  dirty: boolean, detached?: boolean) {
  return !!(dirty && !detached && to && (!from || appKey(from) !== appKey(to) || from.view?.id !== to.view?.id));
}
