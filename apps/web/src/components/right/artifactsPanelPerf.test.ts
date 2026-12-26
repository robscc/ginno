/* PERF-10E 产物面板接线契约（源码断言，Node 无 DOM；真实浏览器行为由
 * packaged UI e2e 覆盖，范式同 rightCompact.test.tsx）。
 *
 * 钉住四件事，防止优化被回退：
 *  1. 列表只渲染已挂载的前 visibleEntryCount 条（不再全量 map）；
 *  2. 分组 memo 化、折叠结果按组缓存，折叠组不触发 fold 构造；
 *  3. 图片缩略图走共享登记表缓存 + 可视范围门控（不再每行 listFiles()）；
 *  4. 触底分片追加 + 跳转定位（mountedFor / scrollIntoView）都在。
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const src = (name: string) =>
  readFileSync(fileURLToPath(new URL(`./${name}`, import.meta.url)), "utf8");
const PANEL = src("ArtifactsPanel.tsx");
const LIST = src("artifactsList.ts");
const THUMBS = src("artifactThumbnails.ts");

const SECTION = (text: string, from: string, to: string) => {
  const i = text.indexOf(from);
  const j = text.indexOf(to, i);
  expect(i).toBeGreaterThan(-1);
  expect(j).toBeGreaterThan(i);
  return text.slice(i, j);
};

describe("PERF-10E：列表分片挂载", () => {
  it("列表主体只渲染 entries.slice(0, visibleEntryCount)，不再全量 map", () => {
    expect(PANEL).toContain("{g.ready && entries.slice(0, visibleEntryCount).map(renderEntry)}");
    expect(PANEL).not.toContain("foldImageRuns(visibleItems).map(renderFoldedRow)");
    expect(PANEL).not.toContain("foldImageRuns(grp.items).map(renderFoldedRow)");
    expect(PANEL).not.toMatch(/groups\.map\(\(grp\) => \{/);
  });

  it("首屏档位来自 artifactsList 常量，过滤 / scope 切换重置", () => {
    expect(PANEL).toContain("useState(INITIAL_ENTRIES)");
    expect(PANEL).toContain("}, [scope, artifactQuery]);");
    expect(PANEL).toContain("mountLimit(entries.length, mountedEntries)");
    expect(LIST).toContain("export const INITIAL_ENTRIES = 60;");
    expect(LIST).toContain("export const ENTRY_CHUNK = 60;");
  });

  it("滚动触底按片追加（事件驱动，无定时器轮询）", () => {
    const scroll = SECTION(PANEL, "onScroll={(e) => {", "{/* ready 之前列表还是空的");
    expect(scroll).toContain("el.scrollHeight - el.scrollTop - el.clientHeight <= LOAD_AHEAD_PX");
    expect(scroll).toContain("growEntries()");
    expect(PANEL).toContain("growMounted(m, entriesLengthRef.current, ENTRY_CHUNK)");
    expect(PANEL).not.toMatch(/setInterval\(/);
    expect(THUMBS).not.toMatch(/setInterval\(/);
    expect(LIST).not.toMatch(/setInterval\(/);
  });

  it("键盘 Tab 到已挂载区间末尾前 5 行时同样追加下一片", () => {
    const focus = SECTION(PANEL, "onFocus={(e) => {", "{/* ready 之前列表还是空的");
    expect(focus).toContain('closest?.("[data-artifact-row]")');
    expect(focus).toContain("idx >= rows.length - 5");
    expect(focus).toContain("growEntries()");
  });
});

describe("PERF-10E：按组缓存与折叠组跳过构造", () => {
  it("分组走 useMemo + groupArtifacts；折叠结果走 createGroupRowCache", () => {
    expect(PANEL).toContain("groupArtifacts(visibleItems, scope, ungroupedTitle)");
    expect(PANEL).toContain("createGroupRowCache()");
    expect(PANEL).toContain("buildEntries({ scope, rows: currentRows, groups, cache: groupCache, collapsed })");
    expect(PANEL).toContain("groupCache.prune(new Set(groups.map((grp) => grp.id)))");
  });

  it("折叠的组只出标题条目，不调用 cache.rowsFor", () => {
    const entries = SECTION(LIST, "export function buildEntries", "// ---- 分片挂载");
    expect(entries).toContain("if (isCollapsed) continue;");
    expect(entries.indexOf("if (isCollapsed) continue;")).toBeLessThan(
      entries.indexOf("cache.rowsFor(grp)"),
    );
  });
});

describe("PERF-10E：图片缩略图可视范围门控 + 共享登记表", () => {
  const imageRow = SECTION(PANEL, "function ImageGroupRow({", "function MetaRow(");

  it("不再每个折叠条各自 api.listFiles()；改用共享 loadFileRegistry", () => {
    expect(PANEL).not.toContain("api.listFiles()");
    expect(imageRow).toContain("loadFileRegistry()");
    expect(imageRow).toContain("refsToFileIdMap(files, shown)");
    expect(THUMBS).toContain("export function loadFileRegistry");
    expect(THUMBS).toContain("REGISTRY_TTL_MS = 30_000");
  });

  it("只有靠近视口才解析/渲染缩略图；滚远卸载 <img>", () => {
    expect(imageRow).toContain("useNearViewport(rootRef)");
    expect(imageRow).toContain("if (!near) return;");
    expect(imageRow).toContain("near && fileId ? (");
    expect(imageRow).toContain('loading="lazy"');
    expect(THUMBS).toContain("IntersectionObserver");
    expect(THUMBS).toContain('THUMB_ROOT_MARGIN = "240px"');
  });

  it("展开的图片组按片渲染（269 张不再一口气挂 269 行）", () => {
    expect(imageRow).toContain("items.slice(0, expandedShown).map((a) => renderRow(a))");
    expect(imageRow).toContain("growExpandedImages(n, items.length)");
    expect(imageRow).toContain('data-testid="artifact-image-group-more"');
  });
});

describe("PERF-10E：跳转定位（闪高目标可能在未挂载区间 / 折叠组里）", () => {
  it("先 mountedFor 扩窗口再 scrollIntoView；折叠组内的目标先展开", () => {
    expect(PANEL).toContain("findEntryIndexForArtifact(entries, ids)");
    expect(PANEL).toContain("mountedFor(index, m, entriesLengthRef.current)");
    expect(PANEL).toContain("groupContainingArtifact(groups, ids)");
    expect(PANEL).toContain("listRef.current?.querySelector<HTMLElement>(sel)");
    expect(PANEL).toContain('row.scrollIntoView({ block: "nearest" })');
    expect(PANEL).toContain("[data-artifact-row=");
    expect(PANEL).toContain("const visibleById = useMemo(");
  });
});

describe("PERF-10E：保留的既有交互契约", () => {
  it("行仍带 data-artifact-row / 预览按钮 / 行内操作；过滤仍走全量 displayed", () => {
    expect(PANEL).toContain("data-artifact-row={a.id}");
    expect(PANEL).toContain('data-testid="artifact-preview"');
    expect(PANEL).toContain("filterByText(displayed, artifactQuery");
    expect(PANEL).toContain("foldImageRuns(visibleItems)");
    expect(PANEL).toContain("toggleGroup(entry.groupId)");
    expect(PANEL).toContain("aria-expanded={!entry.collapsed}");
  });
});
