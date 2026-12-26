/* PERF-10E：产物面板大列表的纯逻辑层（分组 / 折叠 / 分片挂载 / 定位）。
 *
 * 背景：一次 269 张截图的会话、或「全部」视图里 1500+ 条产物时，旧实现每次
 * render 都重新分组、对每个展开组重算 foldImageRuns，并把全部行一次性挂成
 * React 节点——首屏一次性构造上千行，滚动/悬停都跟着卡。
 *
 * 这里把与 React 无关的部分抽出来（Node 环境可直接测）：
 *   - foldImageRuns：连续的图片折成一行画廊（行为与原实现逐条等价）；
 *   - groupArtifacts：按会话分组（newest-first，未归属垫底）；
 *   - createGroupRowCache：**按组缓存**折叠结果，items 数组引用不变即复用；
 *   - buildEntries：把「分组 + 折叠」摊平成可切片的条目流；**折叠的组只出
 *     标题条目，直接跳过 fold 构造**；
 *   - 分片挂载：INITIAL_ENTRIES / ENTRY_CHUNK / growMounted / mountedFor，
 *     首屏只挂前 N 条，滚到底再按片追加；定位（跳转/闪高）可一次性把窗口
 *     扩到目标条目，随后 scrollIntoView。
 *
 * 过滤（artifactQuery）不在这里做——仍由 lib/sessionTextFilter 对全量
 * displayed 生效（过滤必须全量，不能被窗口截断）。
 */
import type { Artifact } from "@/lib/types";

// ---- P3-2: 图片折叠 ----
// 连续的 image 产物（同一 session）折成一行画廊。折叠只吃「相邻」的图片，
// 因此非图片产物之间的相对顺序与可见性完全不变；一次 269 张截图的会话只
// 占一行（展开后才逐行还原 hover / 删除 / 打开行为）。
export type ArtifactRow =
  | { kind: "item"; item: Artifact }
  | { kind: "images"; key: string; items: Artifact[] };

/** 未归属会话的合成分组 id（不会与 hex session id 冲突）。 */
export const UNGROUPED = "__ungrouped__";

export function foldImageRuns(items: Artifact[]): ArtifactRow[] {
  const rows: ArtifactRow[] = [];
  let run: Artifact[] = [];
  const flush = () => {
    if (run.length === 0) return;
    if (run.length === 1) rows.push({ kind: "item", item: run[0] });
    else
      rows.push({
        kind: "images",
        key: `images:${run[0].session_id ?? ""}:${run[0].id}`,
        items: run,
      });
    run = [];
  };
  for (const a of items) {
    if (a.kind !== "image") {
      flush();
      rows.push({ kind: "item", item: a });
      continue;
    }
    if (run.length > 0 && run[0].session_id !== a.session_id) flush();
    run.push(a);
  }
  flush();
  return rows;
}

// ---- 分组 ----
export interface ArtifactGroup {
  id: string;
  title: string;
  items: Artifact[];
}

/** 「全部」视图按会话分组：沿用 visibleItems 的 newest-first 顺序，未归属垫底。
 *  「当前会话」视图没有分组（返回空数组）。 */
export function groupArtifacts(
  items: Artifact[],
  scope: "current" | "all",
  ungroupedTitle: string,
): ArtifactGroup[] {
  if (scope !== "all") return [];
  const bySession = new Map<string, ArtifactGroup>();
  const ungrouped: Artifact[] = [];
  for (const a of items) {
    const sid = a.session_id || "";
    if (!sid) {
      ungrouped.push(a);
      continue;
    }
    let grp = bySession.get(sid);
    if (!grp) {
      grp = { id: sid, title: sid.slice(0, 8), items: [] };
      bySession.set(sid, grp);
    }
    grp.items.push(a);
  }
  for (const grp of bySession.values()) {
    const titled = grp.items.find((x) => x.session_title);
    if (titled?.session_title) grp.title = titled.session_title;
  }
  const groups = [...bySession.values()];
  if (ungrouped.length) groups.push({ id: UNGROUPED, title: ungroupedTitle, items: ungrouped });
  return groups;
}

// ---- 按组缓存 ----
/** 每组的折叠结果缓存：组内 items 数组引用不变（同一次数据/过滤结果）就复用
 *  上次的 rows，避免每次 render 重算 foldImageRuns。 */
export interface GroupRowCache {
  rowsFor(group: ArtifactGroup): ArtifactRow[];
  /** 丢掉已不存在的组（过滤 / 数据变化后调用），防止缓存无限增长。 */
  prune(liveIds: Set<string>): void;
  readonly size: number;
}

export function createGroupRowCache(): GroupRowCache {
  const cache = new Map<string, { items: Artifact[]; rows: ArtifactRow[] }>();
  return {
    rowsFor(group) {
      const hit = cache.get(group.id);
      if (hit && hit.items === group.items) return hit.rows;
      const rows = foldImageRuns(group.items);
      cache.set(group.id, { items: group.items, rows });
      return rows;
    },
    prune(liveIds) {
      for (const id of [...cache.keys()]) if (!liveIds.has(id)) cache.delete(id);
    },
    get size() {
      return cache.size;
    },
  };
}

// ---- 条目流（分组标题 + 行）----
export type ListEntry =
  | { kind: "header"; key: string; groupId: string; title: string; count: number; collapsed: boolean }
  | { kind: "row"; key: string; row: ArtifactRow; groupId?: string };

function rowKey(row: ArtifactRow): string {
  return row.kind === "item" ? `item:${row.item.id}` : row.key;
}

/** 把「当前会话的折叠行」或「全部分组」摊平成可切片的条目流。
 *  折叠的组只出标题条目——**不调用 cache.rowsFor**，即不构造该组的行。 */
export function buildEntries({
  scope,
  rows,
  groups,
  cache,
  collapsed,
}: {
  scope: "current" | "all";
  rows: ArtifactRow[];
  groups: ArtifactGroup[];
  cache: GroupRowCache;
  collapsed: Set<string>;
}): ListEntry[] {
  if (scope !== "all") {
    return rows.map((row) => ({ kind: "row", key: rowKey(row), row }) as ListEntry);
  }
  const out: ListEntry[] = [];
  for (const grp of groups) {
    const isCollapsed = collapsed.has(grp.id);
    out.push({
      kind: "header",
      key: `header:${grp.id}`,
      groupId: grp.id,
      title: grp.title,
      count: grp.items.length,
      collapsed: isCollapsed,
    });
    if (isCollapsed) continue;
    for (const row of cache.rowsFor(grp)) {
      out.push({ kind: "row", key: `${grp.id}:${rowKey(row)}`, row, groupId: grp.id });
    }
  }
  return out;
}

// ---- 分片挂载（按需挂载）----
/** 首屏挂载条目数。60 条 × 约 36px ≈ 两屏多，足够铺满并留滚动余量。 */
export const INITIAL_ENTRIES = 60;
/** 滚到底部附近时每次追加的条目数。 */
export const ENTRY_CHUNK = 60;
/** 距底部多少像素内触发追加。 */
export const LOAD_AHEAD_PX = 320;
/** 展开图片组时每次渲染的张数（269 张截图展开不再一口气挂 269 行）。 */
export const EXPANDED_IMAGE_CHUNK = 40;
/** 跳转定位时目标条目后额外多挂的上下文条目数。 */
export const FLASH_CONTEXT = 8;

export function mountLimit(total: number, mounted: number): number {
  if (total <= 0) return 0;
  return Math.min(total, Math.max(0, mounted));
}

/** 滚动触底追加：返回下一档已挂载条目数（不会超过 total）。 */
export function growMounted(current: number, total: number, step = ENTRY_CHUNK): number {
  if (current >= total) return total;
  return Math.min(total, current + Math.max(1, step));
}

/** 跳转定位：把挂载窗口一次性扩到「目标条目 + 上下文」，返回新的已挂载数。 */
export function mountedFor(targetIndex: number, current: number, total: number): number {
  if (targetIndex < 0) return mountLimit(total, current);
  return Math.min(total, Math.max(current, targetIndex + 1 + FLASH_CONTEXT));
}

/** 跳转定位辅助：这些产物 id 落在哪个分组里（折叠组里找不到行条目时，
 *  先展开该组再定位）。找不到返回 null。 */
export function groupContainingArtifact(groups: ArtifactGroup[], ids: string[]): string | null {
  if (!ids.length) return null;
  const want = new Set(ids);
  for (const grp of groups) {
    if (grp.items.some((it) => want.has(it.id))) return grp.id;
  }
  return null;
}

/** 条目流里第一个包含这些产物 id 的行条目下标（图片折叠行按其成员匹配）。 */
export function findEntryIndexForArtifact(entries: ListEntry[], ids: string[]): number {
  if (!ids.length) return -1;
  const want = new Set(ids);
  for (let i = 0; i < entries.length; i++) {
    const e = entries[i];
    if (e.kind !== "row") continue;
    if (e.row.kind === "item") {
      if (want.has(e.row.item.id)) return i;
    } else if (e.row.items.some((it) => want.has(it.id))) {
      return i;
    }
  }
  return -1;
}

/** 展开的图片组按片递增：返回下一档可见张数。 */
export function growExpandedImages(current: number, total: number, step = EXPANDED_IMAGE_CHUNK): number {
  if (current >= total) return total;
  return Math.min(total, current + Math.max(1, step));
}

// ---- 图片缩略图：ref → file id 解析 ----
export interface FileRegistryEntry {
  id: string;
  path: string;
  artifact_id?: string | null;
}

/** 产物只带路径（ref），缩略图要 registry 的 file id：按 ref / artifact_id
 *  在文件登记表里查一次，查不到就留给占位图标。 */
export function refsToFileIdMap(
  files: FileRegistryEntry[],
  items: Pick<Artifact, "id" | "ref" | "origin">[],
): Record<string, string> {
  const byPath = new Map<string, string>();
  const byArtifact = new Map<string, string>();
  for (const f of files) {
    if (f.path) byPath.set(f.path, f.id);
    if (f.artifact_id) byArtifact.set(f.artifact_id, f.id);
  }
  const out: Record<string, string> = {};
  for (const a of items) {
    if (a.origin === "remote") continue;
    const id = byPath.get(a.ref) ?? byArtifact.get(a.id);
    if (id) out[a.ref] = id;
  }
  return out;
}
