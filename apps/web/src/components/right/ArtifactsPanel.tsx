"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import rowStyles from "./ArtifactRow.module.css";
import {
  AlertTriangle,
  Boxes,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  ExternalLink,
  FileSpreadsheet,
  FileText,
  FolderOpen,
  Image as ImageIcon,
  Info,
  Link2,
  Loader2,
  Pencil,
  Search,
  Trash2,
  Workflow,
  X,
} from "lucide-react";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import { isDesktop } from "@/lib/desktop";
import { pushNotice } from "@/lib/notice";
import { ConfirmModal, hasOpenConfirmModal } from "@/components/ConfirmModal";
import { PANEL_PAD_X, PanelHeader } from "./PanelHeader";
import { FILE_MISSING_EVENT } from "@/components/chat/FileViewer";
import type { Artifact, ArtifactMeta } from "@/lib/types";
import { filterByText } from "@/lib/sessionTextFilter";
import {
  ENTRY_CHUNK,
  EXPANDED_IMAGE_CHUNK,
  INITIAL_ENTRIES,
  LOAD_AHEAD_PX,
  buildEntries,
  createGroupRowCache,
  findEntryIndexForArtifact,
  foldImageRuns,
  groupArtifacts,
  groupContainingArtifact,
  growExpandedImages,
  growMounted,
  mountLimit,
  mountedFor,
  refsToFileIdMap,
  type ArtifactGroup,
  type ArtifactRow,
  type GroupRowCache,
  type ListEntry,
} from "./artifactsList";
import { clearFileRegistry, loadFileRegistry, useNearViewport } from "./artifactThumbnails";

export const ICON: Record<string, typeof FileText> = {
  workflow: Workflow,
  link: Link2,
  doc: FileText,
  file: FileSpreadsheet,
  image: ImageIcon,
};

// kind → 文案 key 的固定映射（值是 right.artifacts 下的 key，翻译在渲染时按
// locale 取——模块层不能调用 hook）。
export const KIND_LABEL: Record<
  string,
  "kind.file" | "kind.doc" | "kind.link" | "kind.workflow" | "kind.image"
> = {
  file: "kind.file",
  doc: "kind.doc",
  link: "kind.link",
  workflow: "kind.workflow",
  image: "kind.image",
};

// Registry file kinds — the classification that steers prompt tool guidance
// (schema summary shown for tables, parse_document for documents).
export const FILE_KINDS = ["spreadsheet", "table", "document", "presentation", "pdf", "data", "text", "image"];
// 同上：file_kind → 文案 key 映射。
export const FILE_KIND_LABEL: Record<string, "fileKind.spreadsheet" | "fileKind.table" | "fileKind.document" | "fileKind.presentation" | "fileKind.pdf" | "fileKind.data" | "fileKind.text" | "fileKind.image" | "fileKind.unknown"> = {
  spreadsheet: "fileKind.spreadsheet",
  table: "fileKind.table",
  document: "fileKind.document",
  presentation: "fileKind.presentation",
  pdf: "fileKind.pdf",
  data: "fileKind.data",
  text: "fileKind.text",
  image: "fileKind.image",
  unknown: "fileKind.unknown",
};

// P3-1: scope toggle persistence + the synthetic group for artifacts with no
// session_id (never collides with a hex session id).
const SCOPE_LS_KEY = "ginno.artifacts.scope";

export function fmtBytes(n?: number): string {
  if (n === undefined || n === null) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

async function resolveArtifactFile(artifact: Artifact) {
  if (artifact.origin === "remote") return null;
  const meta = await api.getArtifactMetadata(artifact.id, "default", { includeSchema: false, strict: true });
  return meta;
}

// ---- P3-2: 图片折叠 ----
// 折叠 / 分组 / 分片挂载的纯逻辑在 ./artifactsList（Node 可测）：连续的
// image 产物（同一 session）折成一行画廊，一次 269 张截图的会话只占一行。
// 这里复用同一实现，行为与旧内联版本逐条等价。
export type { ArtifactRow } from "./artifactsList";

/** 一行图片折叠条：最多 4 张缩略图 + 「+N」，点击原地展开成普通行。
 *  PERF-10E：
 *  - 缩略图只在折叠条**靠近可视范围**（IntersectionObserver，预取 240px）时
 *    渲染；滚远即卸载 <img>（回退占位块），解码后的位图可被回收。
 *  - 文件登记表走共享缓存（./artifactThumbnails 的 loadFileRegistry），
 *    多个折叠条共用一次 listFiles，不再每个挂载各发一次。
 *  - 展开后按片渲染（EXPANDED_IMAGE_CHUNK 张/次，其余靠「+N 张图片」按钮
 *    继续展开），269 张截图展开不会一口气挂 269 行。 */
export function ImageGroupRow({
  items,
  expanded,
  onToggle,
  renderRow,
  label,
  moreLabel,
  hint,
  moreButtonLabel,
  revealId,
}: {
  items: Artifact[];
  expanded: boolean;
  onToggle: () => void;
  renderRow: (a: Artifact) => React.ReactNode;
  label: string;
  moreLabel: string;
  hint: string;
  moreButtonLabel: (remaining: number) => string;
  revealId?: string;
}) {
  const shown = items.slice(0, 4);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const near = useNearViewport(rootRef);
  // 产物只带路径（ref），缩略图需要 registry 的 file id；按 ref 解析一次，
  // 解析不到就退回占位图标（不阻塞折叠本体的渲染）。只有靠近可视范围才解析。
  const refsKey = shown.map((a) => a.ref).join("|");
  const [fileIdByRef, setFileIdByRef] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!near) return;
    let alive = true;
    if (!refsKey) {
      setFileIdByRef({});
      return;
    }
    void loadFileRegistry()
      .then((files) => {
        if (!alive) return;
        setFileIdByRef(refsToFileIdMap(files, shown));
      })
      .catch(() => {
        /* sidecar 抖动——保持占位图标 */
      });
    return () => {
      alive = false;
    };
    // refsKey 已经完整表达 shown 的内容；不要因每次 render 的新数组重发请求。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refsKey, near]);

  // 展开后的分片：默认 40 张，点「+N 张图片」再放一片。
  const [expandedLimit, setExpandedLimit] = useState(EXPANDED_IMAGE_CHUNK);
  useEffect(() => {
    if (!expanded) setExpandedLimit(EXPANDED_IMAGE_CHUNK);
  }, [expanded]);
  const expandedShown = expanded ? mountLimit(items.length, expandedLimit) : 0;
  // PERF-10E：flash 目标可能藏在折叠画廊里。展开后先按片扩到目标，
  // 目标行真正挂载后再滚动到位（父级的 scrollIntoView 找不到未挂载的行）。
  const revealIndex = revealId ? items.findIndex((a) => a.id === revealId) : -1;
  useEffect(() => {
    if (!expanded || revealIndex < 0) return;
    setExpandedLimit((n) => mountedFor(revealIndex, n, items.length));
  }, [expanded, revealIndex, items.length]);
  useEffect(() => {
    if (!expanded || revealIndex < 0 || expandedShown <= revealIndex) return;
    let raf = 0;
    const sel = `[data-artifact-row="${typeof CSS !== "undefined" && CSS.escape ? CSS.escape(revealId!) : revealId}"]`;
    const scrollToRow = () => {
      const row = rootRef.current?.querySelector<HTMLElement>(sel);
      if (row) {
        row.scrollIntoView({ block: "nearest" });
        return;
      }
      raf = window.requestAnimationFrame(scrollToRow);
    };
    scrollToRow();
    return () => window.cancelAnimationFrame(raf);
  }, [expanded, revealId, revealIndex, expandedShown]);

  return (
    <div
      ref={rootRef}
      className="overflow-hidden rounded-lg border border-line/70 bg-card/20"
    >
      <button
        onClick={onToggle}
        aria-expanded={expanded}
        title={hint}
        className="flex w-full items-center gap-2 px-2 py-1.5 text-left transition-colors hover:bg-card/50"
      >
        <ImageIcon className="h-4 w-4 shrink-0 text-violet" />
        <span className="shrink-0 text-xs text-txt">{label}</span>
        <span className="ml-auto flex shrink-0 items-center gap-1">
          {shown.map((a) => {
            const fileId = fileIdByRef[a.ref];
            return near && fileId ? (
              <img
                key={a.id}
                src={api.fileInlineUrl(fileId, a.created)}
                alt={a.name}
                title={a.name}
                loading="lazy"
                decoding="async"
                className="h-7 w-9 rounded border border-line/60 object-cover"
                onError={(e) => {
                  e.currentTarget.style.visibility = "hidden";
                }}
              />
            ) : (
              <span
                key={a.id}
                title={a.name}
                data-thumb-placeholder={near ? undefined : "off-screen"}
                className="flex h-7 w-9 items-center justify-center rounded border border-line/60 bg-card2/60"
              >
                <ImageIcon className="h-3 w-3 text-faint" />
              </span>
            );
          })}
          {items.length > 4 && (
            <span className="rounded-full bg-card2 px-1.5 py-0.5 text-[10px] text-faint">
              {moreLabel}
            </span>
          )}
          {expanded ? (
            <ChevronDown className="h-3.5 w-3.5 text-faint" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-faint" />
          )}
        </span>
      </button>
      {expanded && (
        <div className="space-y-0.5 border-t border-line/60 px-1 py-1">
          {items.slice(0, expandedShown).map((a) => renderRow(a))}
          {expandedShown < items.length && (
            <button
              type="button"
              onClick={() => setExpandedLimit((n) => growExpandedImages(n, items.length))}
              data-testid="artifact-image-group-more"
              className="w-full rounded-md px-2 py-1.5 text-center text-[11px] text-muted hover:bg-card/50 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet"
            >
              {moreButtonLabel(items.length - expandedShown)}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

export function MetaRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline gap-2">
      <span className="w-14 shrink-0 text-[11px] text-faint">{label}</span>
      <div className="min-w-0 flex-1">{children}</div>
    </div>
  );
}

import { ArtifactMetaCard, type Rect } from "./ArtifactMetaCard";

export { ArtifactMetaCard, type Rect } from "./ArtifactMetaCard";

export function ArtifactsPanel() {
  const g = useGinno();
  // i18n：产物列表框架文案（产物名/路径是用户数据，不翻译）
  const t = useTranslations("right.artifacts");
  const tc = useTranslations("right.common");
  const tf = useTranslations("composer.fileFailure");
  const flashing = new Set(g.flashArtifactIds);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [doneId, setDoneId] = useState<string | null>(null);
  // Delete is confirmed via an in-app modal (window.confirm is unreliable in
  // the Tauri webview), so an accidental trash click never deletes anything.
  const [deleteTarget, setDeleteTarget] = useState<Artifact | null>(null);
  // Hover inspector: {artifact snapshot, anchor rect, edit flag}
  const [hover, setHover] = useState<{ a: Artifact; rect: Rect } | null>(null);
  const [inspectorEditing, setInspectorEditing] = useState(false);
  const [inspectorPinned, setInspectorPinned] = useState(false);
  const enterTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const leaveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // ---- P3-1 scope toggle: 当前会话 / 全部 (persisted; auto-defaults to the
  // active session, or 全部 when no session is selected) ----
  const [scopePref, setScopePref] = useState<"current" | "all" | null>(() => {
    if (typeof window === "undefined") return null;
    try {
      const v = localStorage.getItem(SCOPE_LS_KEY);
      if (v === "current" || v === "all") return v;
    } catch {
      /* storage unavailable — fall back to the auto default */
    }
    return null;
  });
  const scope: "current" | "all" = scopePref === "all" || !g.activeSessionId ? "all" : "current";
  const chooseScope = (s: "current" | "all") => {
    setScopePref(s);
    try {
      localStorage.setItem(SCOPE_LS_KEY, s);
    } catch {
      /* ignore */
    }
  };

  // ---- P3-2 rows whose file turned out to be gone (first failure only;
  // in-memory). FileViewer broadcasts the file id, mapped back to the row. ----
  const [failedIds, setFailedIds] = useState<Set<string>>(() => new Set());
  const fileToArtifactRef = useRef<Map<string, string>>(new Map());
  useEffect(() => {
    const onMissing = (e: Event) => {
      const fileId = (e as CustomEvent<{ fileId?: string }>).detail?.fileId;
      if (!fileId) return;
      const artId = fileToArtifactRef.current.get(fileId);
      if (!artId) return;
      setFailedIds((prev) => (prev.has(artId) ? prev : new Set(prev).add(artId)));
    };
    window.addEventListener(FILE_MISSING_EVENT, onMissing);
    return () => window.removeEventListener(FILE_MISSING_EVENT, onMissing);
  }, []);

  // ---- P3-1 全部 view: collapsible session groups (collapsed ids are
  // in-memory only, deliberately not persisted) ----
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const toggleGroup = (id: string) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const reloadProjectArtifacts = g.reloadProjectArtifacts;
  useEffect(() => {
    // The store keeps the project-wide list for the @ menu; refresh it when
    // the 全部 view is opened so cross-session rows are current.
    if (scope === "all") void reloadProjectArtifacts();
  }, [scope, reloadProjectArtifacts]);

  // 当前会话：store 的 artifacts 已按 active session 取回，这里再按 session_id
  // 过滤一次，保证视图语义与需求一致（顺序沿用 newest-first）。
  const currentItems = useMemo(
    () => g.artifacts.filter((a) => a.session_id === g.activeSessionId),
    [g.artifacts, g.activeSessionId],
  );
  // 全部：g.projectArtifacts 是项目级全量（@ 菜单同源），合并 store 的 scoped
  // 记录以拿到编辑后的最新名称，并补上项目列表尚未刷新的新条目；按 created
  // 重新排序保证 newest-first 与分组顺序一致。
  const allItems = useMemo(() => {
    const scopedById = new Map(g.artifacts.map((a) => [a.id, a]));
    const allSource = g.projectArtifacts.length > 0 ? g.projectArtifacts : g.artifacts;
    const knownIds = new Set(allSource.map((a) => a.id));
    return [...allSource, ...g.artifacts.filter((a) => !knownIds.has(a.id))]
      .sort((a, b) => (b.created ?? 0) - (a.created ?? 0))
      .map((a) => scopedById.get(a.id) ?? a);
  }, [g.projectArtifacts, g.artifacts]);
  const scoped = scope === "current" ? currentItems : allItems;
  const [recordsFor, setRecordsFor] = useState<string | null>(null);
  const viewKey = `${scope}/${g.activeSessionId ?? ""}`;
  const showRecords = recordsFor === viewKey;
  const displayed = useMemo(() => showRecords ? scoped : scoped.filter(
    (a) => a.source !== "build" && !a.previous,
  ), [showRecords, scoped]);

  // 产物过滤（2026-11-18 旅程走查 P1-2）：1673 项/单组 493 项的规模下，
  // 分组折叠不够用——scope 切换下方常驻轻量过滤框，标题打分（contains >
  // 拼音首字母 > 子序列，与侧栏同款 lib），对 displayed（当前会话或全部）
  // 生效；kind 作为次级匹配（搜 "md"/"image" 能按类型收窄）。
  const [artifactQuery, setArtifactQuery] = useState("");
  const visibleItems = useMemo(
    () =>
      artifactQuery.trim()
        ? filterByText(displayed, artifactQuery, (a) => `${a.name} ${a.kind ?? ""}`)
        : displayed,
    [displayed, artifactQuery],
  );

  // P3-2：展开的图片折叠条（按折叠键记忆，只在组件内，不持久化）。
  const [expandedImageGroups, setExpandedImageGroups] = useState<Set<string>>(
    () => new Set(),
  );
  const toggleImageGroup = (key: string) => {
    setExpandedImageGroups((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  // Newest session first: allItems is newest-first, so first-seen order of a
  // session id already puts the most recent session on top. 未归属 goes last.
  // PERF-10E：分组 / 折叠 / 条目流全部 memo 化，且按组缓存折叠结果——
  // 旧实现每次 render 都重新分组并重算每个展开组的 foldImageRuns。
  const ungroupedTitle = t("ungrouped");
  const groups = useMemo<ArtifactGroup[]>(
    () => groupArtifacts(visibleItems, scope, ungroupedTitle),
    [visibleItems, scope, ungroupedTitle],
  );
  const groupCacheRef = useRef<GroupRowCache | null>(null);
  if (groupCacheRef.current === null) groupCacheRef.current = createGroupRowCache();
  const groupCache = groupCacheRef.current;
  // 当前会话视图的折叠行（无分组）：同样 memo，避免每次 render 重折。
  const currentRows = useMemo<ArtifactRow[]>(
    () => (scope === "current" ? foldImageRuns(visibleItems) : []),
    [scope, visibleItems],
  );
  const entries = useMemo<ListEntry[]>(() => {
    if (scope === "all") {
      // 过滤 / 数据变化后丢弃已不存在的组的缓存，防止 Map 无限增长。
      groupCache.prune(new Set(groups.map((grp) => grp.id)));
    }
    return buildEntries({ scope, rows: currentRows, groups, cache: groupCache, collapsed });
  }, [scope, currentRows, groups, groupCache, collapsed]);

  // ---- PERF-10E 分片挂载：首屏只挂 INITIAL_ENTRIES 条，滚到底部附近再追加
  // 一片（ENTRY_CHUNK 条）；过滤 / scope 切换后回到首屏档位。
  const [mountedEntries, setMountedEntries] = useState(INITIAL_ENTRIES);
  const entriesLengthRef = useRef(entries.length);
  entriesLengthRef.current = entries.length;
  const listRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    setMountedEntries(INITIAL_ENTRIES);
    // 旧滚动位置在新范围里可能已在底部：不归零会被 onScroll 立刻续载回 120，
    // 让「切 scope 后回到首屏」失效（也会把用户留在错位的行上）。
    if (listRef.current) listRef.current.scrollTop = 0;
  }, [scope, artifactQuery]);
  const visibleEntryCount = mountLimit(entries.length, mountedEntries);
  const hasMoreEntries = visibleEntryCount < entries.length;
  // 滚动触底 / 焦点临近区间末尾：同一帧内只追加一片（事件驱动，无定时器 / 无轮询）。
  const growFrameRef = useRef(0);
  useEffect(() => () => cancelAnimationFrame(growFrameRef.current), []);
  const growEntries = () => {
    if (growFrameRef.current) return;
    growFrameRef.current = requestAnimationFrame(() => {
      growFrameRef.current = 0;
    });
    setMountedEntries((m) => (m >= entriesLengthRef.current ? m : growMounted(m, entriesLengthRef.current, ENTRY_CHUNK)));
  };

  // 悬停卡片与 flash 共用过滤后的记录索引，折叠和未挂载的产物仍可命中。
  const visibleById = useMemo(() => new Map(visibleItems.map((a) => [a.id, a])), [visibleItems]);
  // 全批保留闪高，只按传入顺序定位第一个有效目标。
  const flashTarget = g.flashArtifactIds.find((id) => visibleById.has(id));

  // ---- PERF-10E 跳转定位：闪高目标可能远在未挂载区间——一次性把窗口扩到
  // 目标条目 + 上下文，再滚到该行（替换旧的「只有闪高、深行根本不在 DOM」）。
  useEffect(() => {
    if (!flashTarget) return;
    const ids = [flashTarget];
    const index = findEntryIndexForArtifact(entries, ids);
    if (index < 0) {
      // 目标在折叠的会话组里：先展开那一组，entries 重算后本 effect 会再跑。
      const gid = groupContainingArtifact(groups, ids);
      if (gid && collapsed.has(gid)) {
        setCollapsed((prev) => {
          const next = new Set(prev);
          next.delete(gid);
          return next;
        });
      }
      return;
    }
    setMountedEntries((m) => mountedFor(index, m, entriesLengthRef.current));
    // 图片折叠行没有逐项 [data-artifact-row]：先展开，由 ImageGroupRow 定位。
    const hit = entries[index];
    if (hit.kind === "row" && hit.row.kind === "images") {
      const key = hit.row.key;
      setExpandedImageGroups((prev) => (prev.has(key) ? prev : new Set(prev).add(key)));
    }
    const sel = `[data-artifact-row="${typeof CSS !== "undefined" && CSS.escape ? CSS.escape(flashTarget) : flashTarget}"]`;
    // 等新挂载的行落地后再滚；最多追 3 帧（不是定时轮询）。
    let raf = 0;
    let tries = 0;
    const scrollToRow = () => {
      const row = listRef.current?.querySelector<HTMLElement>(sel);
      if (row) {
        row.scrollIntoView({ block: "nearest" });
        return;
      }
      if (tries++ < 3) raf = window.requestAnimationFrame(scrollToRow);
    };
    const timer = window.setTimeout(scrollToRow, 0);
    return () => {
      window.clearTimeout(timer);
      window.cancelAnimationFrame(raf);
    };
    // 同一目标再次触发时也要重新滚动。
  }, [g.flashArtifactIds, flashTarget, entries, groups, collapsed]);

  // 面板卸载时丢弃共享的缩略图登记表缓存。
  useEffect(() => () => clearFileRegistry(), []);

  const clearTimers = () => {
    if (enterTimer.current) clearTimeout(enterTimer.current);
    if (leaveTimer.current) clearTimeout(leaveTimer.current);
  };

  function showInspector(a: Artifact, el: HTMLElement) {
    const r = el.getBoundingClientRect();
    setHover({ a, rect: { top: r.top, bottom: r.bottom, left: r.left } });
  }
  function scheduleOpen(a: Artifact, el: HTMLElement) {
    if (inspectorEditing || inspectorPinned) return;
    clearTimers();
    enterTimer.current = setTimeout(() => showInspector(a, el), 200);
  }
  function scheduleClose() {
    // Never auto-close while the user has unsaved edits.
    if (inspectorEditing || inspectorPinned) return;
    clearTimers();
    leaveTimer.current = setTimeout(() => setHover(null), 250);
  }
  function cancelClose() {
    if (leaveTimer.current) clearTimeout(leaveTimer.current);
  }

  // File artifacts open in the FileViewer/document preview. The artifact
  // metadata resolves the exact registered path with the server’s normalization.
  async function openArtifact(a: Artifact) {
    if ((a.kind !== "file" && a.kind !== "image") || !a.ref) return;
    try {
      const meta = await resolveArtifactFile(a);
      if (meta && !meta.ok) throw new Error(meta.error || "Artifact lookup failed");
      const entry = meta?.file;
      if (entry && meta?.exists !== false) {
        setFailedIds((prev) => {
          if (!prev.has(a.id)) return prev;
          const next = new Set(prev);
          next.delete(a.id);
          return next;
        });
        // Remember the reverse mapping so FILE_MISSING_EVENT can dim this row.
        fileToArtifactRef.current.set(entry.id, a.id);
        g.openPreview({ id: entry.id, name: entry.name, path: entry.path, kind: entry.kind, mtime: entry.mtime });
        return;
      }
      // 远端产物（远端会话 attach_ref 落地条目）：ref 是对端机器上的路径，
      // 注册表永远查不到——旧版静默返回就是「点了没反应」。明确提示远端
      // 来源与路径，本机打不开是事实而不是故障。
      if (a.origin === "remote") {
        pushNotice("info", t("remoteNotice", { name: a.name, path: a.ref }), {
          dedupeKey: `remote-artifact:${a.id}`,
          inbox: false,
        });
        return;
      }
      setFailedIds((prev) => new Set(prev).add(a.id));
      pushNotice("error", entry ? tf("fileMoved") : t("unregisteredFile", { name: a.name, path: a.ref }), {
        dedupeKey: `artifact-preview:${a.id}`,
        inbox: false,
      });
    } catch (error) {
      setFailedIds((prev) => new Set(prev).add(a.id));
      const key = error instanceof TypeError ? "connectionFailed" : "fileLookupFailed";
      pushNotice("error", t(key, { name: a.name }), {
        dedupeKey: `artifact-preview:${a.id}`,
        inbox: false,
      });
    }
  }

  async function runFileAction(
    e: React.MouseEvent, a: Artifact, action: "openExternal" | "reveal" | "download",
  ) {
    e.stopPropagation();
    if ((a.kind !== "file" && a.kind !== "image") || !a.ref || busyId) return;
    const report = (reason: string) => pushNotice("error", t("fileActionFailed", {
      action: t(action), name: a.name, reason,
    }), { dedupeKey: `artifact-${action}:${a.id}`, inbox: false });
    if (a.origin === "remote") {
      report(tf("remoteFile", { path: a.ref }));
      return;
    }
    const desktop = isDesktop();
    setBusyId(a.id);
    try {
      const meta = await resolveArtifactFile(a);
      if (meta && !meta.ok) {
        report(t("artifactUnavailable"));
        return;
      }
      const entry = meta?.file;
      if (!entry) {
        report(tf(meta?.exists === false ? "fileMoved" : "fileUnregistered"));
        return;
      }
      const result = action === "openExternal" ? await api.openFileExternal(entry.id)
        : action === "reveal" ? await api.revealFileInFileManager(entry.id)
        : desktop ? await api.saveFileToDownloads(entry.id) : await api.downloadFile(entry.id, entry.name);
      if (!result.ok) {
        report(tf(result.reason, { status: result.status ?? 0, detail: result.error ?? "" }));
      } else if (action === "download" && desktop) {
        setDoneId(a.id);
        window.setTimeout(() => setDoneId((d) => (d === a.id ? null : d)), 2500);
      }
    } catch (error) {
      const status = (error as { ginnoStatus?: number })?.ginnoStatus;
      report(status ? tf("httpFailed", { status, detail: "" })
        : tf(error instanceof TypeError ? "connectionFailed" : "requestFailed"));
    } finally {
      setBusyId(null);
    }
  }

  const confirmDelete = () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target) return;
    void (async () => {
      await g.removeArtifact(target.id);
      // removeArtifact only mutates the session-scoped list; refresh the
      // project-wide list so the 全部 view drops the row too.
      if (scope === "all") await reloadProjectArtifacts();
    })();
  };

  // Shared row renderer for both views — hover card / preview / download /
  // delete behave identically. Retry only resolves the stored reference.
  const renderRow = (a: Artifact) => {
    const Ic = ICON[a.kind] || FileText;
    const clickable = (a.kind === "file" || a.kind === "image") && !!a.ref;
    const failed = failedIds.has(a.id);
    const row = (
      <div
        data-source={a.source}
        data-artifact-row={a.id}
        onClick={(e) => {
          if (clickable) {
            clearTimers();
            setInspectorPinned(false);
            setInspectorEditing(false);
            setHover(null);
            void openArtifact(a);
          }
          e.stopPropagation();
        }}
        onMouseEnter={(e) => scheduleOpen(a, e.currentTarget)}
        onMouseLeave={scheduleClose}
        title={clickable ? t("clickPreview") : t("hoverMeta")}
        data-clickable={clickable ? "true" : "false"}
        className={`${rowStyles.row} group flex min-w-0 items-center gap-2 rounded-md px-2 py-1.5 transition-colors ${
          flashing.has(a.id) ? "bg-violet/15 ring-1 ring-violet/40" : "hover:bg-card/50"
        } ${clickable ? "cursor-pointer" : ""} ${failed ? "opacity-60" : ""}`}
      >
        <Ic className="h-4 w-4 shrink-0 text-violet" />
        {/* 文件名 = 独立的键盘可点预览入口（原生 button，Tab/Enter 直达预览）；
            行容器的 onClick 只服务鼠标/触屏整行点击。 */}
        {clickable ? (
          <button
            type="button"
            title={t("clickPreview")}
            aria-label={t("previewName", { name: a.name })}
            data-testid="artifact-preview"
            onClick={(e) => {
              e.stopPropagation();
              clearTimers();
              setInspectorPinned(false);
              setInspectorEditing(false);
              setHover(null);
              void openArtifact(a);
            }}
            className={`${rowStyles.name} min-h-[var(--ui-action-h,28px)] min-w-0 truncate rounded text-left text-meta text-txt hover:text-blue hover:underline focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet`}
          >
            {a.name}
          </button>
        ) : (
          <span className="min-w-0 truncate text-meta text-txt">{a.name}</span>
        )}
        {a.ref && <span className={`${rowStyles.path} min-w-0 truncate text-xs text-faint`} title={a.ref}>{a.ref}</span>}
        {a.origin === "remote" && (
          <span className="shrink-0 rounded-full bg-violet/10 px-1.5 py-0.5 text-[10px] text-violet">
            {t("remoteBadge")}
          </span>
        )}
        <span className={`${rowStyles.actions} ml-auto flex shrink-0 items-center gap-0.5`}>
          {clickable && a.origin !== "remote" && (
            <button type="button" title={t("meta.details")} aria-label={t("meta.details")}
              onClick={(e) => {
                e.stopPropagation();
                clearTimers();
                setInspectorEditing(false);
                setInspectorPinned(true);
                showInspector(a, e.currentTarget.closest<HTMLElement>("[data-artifact-row]") ?? e.currentTarget);
              }}
              className="flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100">
              <Info className="h-3.5 w-3.5" />
            </button>
          )}
          {clickable && (
            <button
              onClick={(e) => void runFileAction(e, a, "openExternal")}
              disabled={busyId !== null}
              title={t("openExternal")}
              aria-label={t("openExternal")}
              data-testid="artifact-open-external"
              className={`flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 ${busyId === a.id ? "opacity-100" : ""}`}
            >
              {busyId === a.id ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <ExternalLink className="h-3.5 w-3.5" />
              )}
            </button>
          )}
          {clickable && (
            <button
              onClick={(e) => void runFileAction(e, a, "reveal")}
              disabled={busyId !== null}
              title={t("reveal")}
              aria-label={t("reveal")}
              data-testid="artifact-reveal"
              className="flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100"
            >
              <FolderOpen className="h-3.5 w-3.5" />
            </button>
          )}
          {clickable && (
            <button
              onClick={(e) => void runFileAction(e, a, "download")}
              disabled={busyId !== null}
              title={t("download")}
              aria-label={t("download")}
              data-testid="artifact-download"
              className={`flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 ${doneId === a.id ? "opacity-100" : ""}`}
            >
              {doneId === a.id ? (
                <Check className="h-3.5 w-3.5 text-emerald-400" />
              ) : (
                <Download className="h-3.5 w-3.5" />
              )}
            </button>
          )}
          <button
            onClick={(e) => {
              e.stopPropagation();
              clearTimers();
              setInspectorPinned(false);
              setInspectorEditing(false);
              setHover(null);
              setDeleteTarget(a);
            }}
            aria-label={t("deleteAria", { name: a.name })}
            title={t("removeHint")}
            data-testid="artifact-delete"
            className="flex h-7 w-7 items-center justify-center rounded-md text-muted hover:bg-card2 hover:text-txt focus-visible:outline focus-visible:outline-1 focus-visible:outline-violet opacity-0 group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 hover:text-red"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </span>
      </div>
    );
    return (
      <div key={a.id} className="min-w-0">
        {row}
        {((showRecords && (a.version || a.source === "build")) || failed) && (
          <div className="select-text break-all px-2 pb-2 text-meta text-muted">
            {[
              a.source === "build" && t("buildResource"),
              a.previous && t("previousVersion"), a.turn_id, a.version, a.ref,
            ].filter(Boolean).join(" · ")}
            {failed && (
              <button type="button" className="ui-action text-yellow" onClick={() => void openArtifact(a)}>
                {t("retryRead")}
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  // P3-2：折叠行渲染——普通行原样委托给 renderRow；图片段渲染成画廊条。
  const renderFoldedRow = (row: ArtifactRow) => {
    if (row.kind === "item") return renderRow(row.item);
    const expanded = expandedImageGroups.has(row.key);
    return (
      <ImageGroupRow
        key={row.key}
        items={row.items}
        expanded={expanded}
        onToggle={() => toggleImageGroup(row.key)}
        renderRow={renderRow}
        label={t("imageGroup", { n: row.items.length })}
        moreLabel={t("imageGroupMore", { n: row.items.length - 4 })}
        hint={t("imageGroupHint")}
        moreButtonLabel={(remaining) => t("imageGroupMore", { n: remaining })}
        revealId={flashTarget}
      />
    );
  };

  // PERF-10E：条目流渲染——只渲染已挂载的前 visibleEntryCount 条（首屏
  // INITIAL_ENTRIES，滚到底按片追加）；分组标题与行共用同一预算。
  const renderEntry = (entry: ListEntry) => {
    if (entry.kind === "header") {
      return (
        <div key={entry.key} className="pb-0.5">
          <button
            onClick={() => toggleGroup(entry.groupId)}
            aria-expanded={!entry.collapsed}
            className="flex w-full items-center gap-1.5 rounded-md px-1.5 py-1.5 text-left hover:bg-card/40"
          >
            {entry.collapsed ? (
              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-faint" />
            ) : (
              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-faint" />
            )}
            <span className="min-w-0 flex-1 truncate text-[11px] font-medium text-muted" title={entry.title}>
              {entry.title}
            </span>
            <span className="shrink-0 rounded-full bg-card2 px-1.5 py-0.5 text-[10px] text-faint">
              {t("itemsCount", { n: entry.count })}
            </span>
          </button>
        </div>
      );
    }
    return renderFoldedRow(entry.row);
  };

  return (
    <div className="flex h-full flex-col">
      <PanelHeader
        icon={<Boxes className="h-4 w-4 shrink-0 text-muted" />}
        title={t("title")}
        count={g.ready ? visibleItems.length : undefined}
        countLabel={t("itemsCount", { n: visibleItems.length })}
      />
      {/* P3-1 视图切换：当前会话 / 全部（选择写入 localStorage） */}
      <div className={`pb-2 ${PANEL_PAD_X}`}>
        <div
          role="group"
          aria-label={t("scope.label")}
          className="inline-flex rounded-lg border border-line bg-card/40 p-0.5"
        >
          <button
            onClick={() => chooseScope("current")}
            disabled={!g.activeSessionId}
            aria-pressed={scope === "current"}
            title={!g.activeSessionId ? t("scope.noSession") : undefined}
            className={`rounded-md px-2.5 py-1 text-[11px] transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
              scope === "current" ? "bg-card2 text-txt" : "text-muted hover:text-txt"
            }`}
          >
            {t("scope.current")}
          </button>
          <button
            onClick={() => chooseScope("all")}
            aria-pressed={scope === "all"}
            className={`rounded-md px-2.5 py-1 text-[11px] transition-colors ${
              scope === "all" ? "bg-card2 text-txt" : "text-muted hover:text-txt"
            }`}
          >
            {t("scope.all")}
          </button>
        </div>
        <div className="mt-1 flex flex-wrap gap-1">
          {([false, true] as const).map((all) => (
            <button key={String(all)} type="button" aria-pressed={showRecords === all}
              onClick={() => setRecordsFor(all ? viewKey : null)}
              className={`ui-action text-body ${showRecords === all ? "bg-violet/10 text-violet" : "text-muted"}`}>
              {t(all ? "records" : "deliveries")}
            </button>
          ))}
        </div>
        {/* P1-2 产物过滤：标题/拼音首字母/kind 打分匹配，scope 范围内生效。 */}
        <div className="mt-1.5 flex items-center gap-1.5 rounded-lg border border-line bg-card/40 px-2 py-1">
          <Search className="h-3.5 w-3.5 shrink-0 text-faint" />
          <input
            value={artifactQuery}
            onChange={(e) => setArtifactQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") setArtifactQuery("");
            }}
            placeholder={t("filterPlaceholder")}
            aria-label={t("filterPlaceholder")}
            className="w-full bg-transparent text-[12px] text-txt outline-none placeholder:text-faint"
          />
          {artifactQuery && (
            <>
              <span className="shrink-0 font-mono text-[10px] text-faint">
                {visibleItems.length}/{displayed.length}
              </span>
              <button
                onClick={() => setArtifactQuery("")}
                aria-label={tc("clearFilter")}
                className="shrink-0 rounded p-0.5 text-faint hover:bg-card2 hover:text-txt"
              >
                <X className="h-3 w-3" />
              </button>
            </>
          )}
        </div>
      </div>
      <div
        ref={listRef}
        data-artifact-list=""
        className={`flex-1 space-y-0.5 overflow-y-auto py-1 ${PANEL_PAD_X}`}
        onScroll={(e) => {
          clearTimers();
          if (!inspectorEditing) setHover(null);
          // PERF-10E：滚到距底 LOAD_AHEAD_PX 内追加下一片（事件驱动）。
          const el = e.currentTarget;
          if (el.scrollHeight - el.scrollTop - el.clientHeight <= LOAD_AHEAD_PX) growEntries();
        }}
        onFocus={(e) => {
          // PERF-10E：键盘 Tab 走到已挂载区间的最后 5 行时提前追加下一片，
          // 让 Tab 能一路走进尚未挂载的行（与触底追加同源，无定时器）。
          if (!hasMoreEntries) return;
          // 每个顶层子节点对应一个挂载条目，展开画廊内的图片共用画廊下标。
          const row = e.target.closest?.("[data-artifact-row]");
          const entry = row?.parentElement === e.currentTarget
            ? row
            : e.target.closest("[data-artifact-list] > *");
          if (!entry) return;
          const rows = e.currentTarget.children;
          const idx = Array.prototype.indexOf.call(rows, entry);
          if (idx >= 0 && idx >= rows.length - 5) growEntries();
        }}
      >
        {/* ready 之前列表还是空的：渲染骨架行，避免「0 + 空态」在冷启动时闪一下。 */}
        {!g.ready &&
          [0, 1, 2].map((i) => (
            <div key={i} className="flex items-center gap-2 px-1 py-2" aria-hidden>
              <span className="h-3.5 w-3.5 shrink-0 animate-pulse rounded bg-line2/70" />
              <span className="h-3 flex-1 animate-pulse rounded bg-line2/50" />
            </div>
          ))}
        {g.ready && visibleItems.length === 0 && (
          <div className="px-1 py-6 text-center text-xs text-faint">
            {artifactQuery.trim()
              ? t("noMatch", { q: artifactQuery.trim() })
              : scoped.length > 0 ? t("recordsOnly")
              : scope === "current"
                ? t("emptyCurrent")
                : t("empty")}
          </div>
        )}
        {/* PERF-10E：只渲染已挂载的前 visibleEntryCount 条（首屏 INITIAL_ENTRIES，
            触底按片追加）；分组标题与行共用同一预算。 */}
        {g.ready && entries.slice(0, visibleEntryCount).map(renderEntry)}
      </div>

      {hover && (() => {
        // Always render against the LIVE store record, not the snapshot taken
        // on hover — otherwise edits (rename etc.) wouldn't show until close.
        // If it was deleted while open, drop the popover.
        const live =
          visibleById.get(hover.a.id) ?? g.artifacts.find((x) => x.id === hover.a.id);
        if (!live) return null;
        return (
          <div onMouseEnter={cancelClose} onMouseLeave={scheduleClose}>
            <ArtifactMetaCard
              key={live.id}
              artifact={live}
              rect={hover.rect}
              editing={inspectorEditing}
              setEditing={setInspectorEditing}
              onPin={() => {
                clearTimers();
                setInspectorPinned(true);
              }}
              onRelinked={() => {
                setFailedIds((prev) => {
                  const next = new Set(prev);
                  next.delete(live.id);
                  return next;
                });
                if (scope === "all") void reloadProjectArtifacts();
              }}
              onClose={() => {
                clearTimers();
                setInspectorPinned(false);
                setInspectorEditing(false);
                setHover(null);
              }}
            />
          </div>
        );
      })()}

      {deleteTarget && (
        <ConfirmModal
          title={t("removeTitle")}
          message={t("removeMessage", { name: deleteTarget.name })}
          confirmLabel={t("remove")}
          onConfirm={confirmDelete}
          onCancel={() => setDeleteTarget(null)}
        />
      )}
    </div>
  );
}
