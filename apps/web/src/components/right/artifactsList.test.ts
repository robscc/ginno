/* PERF-10E 产物面板大列表优化的纯逻辑测试 + 合成基准（Node 环境，无 DOM）。
 *
 * 覆盖：图片折叠等价性、分组顺序、按组缓存（折叠组跳过 fold 构造）、分片挂载
 * 的首屏条目数与触底追加、过滤仍对全量生效、跳转定位末行 / 折叠组内目标。
 * 末尾的「合成基准」用 1500+ 条合成产物对比旧路径（每次 render 全量分组 +
 * 全量折叠 + 全量挂载）与新路径（memo + 按组缓存 + 分片）的开销与挂载条目数。
 */
import { describe, expect, it } from "vitest";
import type { Artifact } from "@/lib/types";
import { filterByText } from "@/lib/sessionTextFilter";
import {
  ENTRY_CHUNK,
  EXPANDED_IMAGE_CHUNK,
  FLASH_CONTEXT,
  INITIAL_ENTRIES,
  UNGROUPED,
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
} from "./artifactsList";

function art(partial: Partial<Artifact> & { id: string }): Artifact {
  return {
    kind: "file",
    name: partial.id,
    ref: `/tmp/${partial.id}`,
    created: 1,
    session_id: "s1",
    ...partial,
  };
}

/** 1500 条合成产物：6 个会话 × 混合类型（文件/文档/图片段/链接），
 *  图片按 12 张一段连续出现（→ 折叠成 1 行画廊）。 */
function synthArtifacts(n = 1500): Artifact[] {
  const out: Artifact[] = [];
  for (let i = 0; i < n; i++) {
    const session = `sess-${String(Math.floor(i / 250)).padStart(2, "0")}`;
    const mod = i % 20;
    const kind = mod === 0 || mod === 1 ? "doc" : mod >= 10 && mod < 16 ? "image" : mod === 19 ? "link" : "file";
    out.push(
      art({
        id: `a-${String(i).padStart(4, "0")}`,
        kind,
        name: kind === "image" ? `shot-${i}.png` : `report-${i}.md`,
        ref: `/tmp/${session}/report-${i}.md`,
        created: n - i, // newest-first
        session_id: session,
        session_title: `会话 ${session}`,
      }),
    );
  }
  return out;
}

// ---- 旧路径基线（重构前 ArtifactsPanel 的内联实现，逐条等价）--------------
function baselineFold(items: Artifact[]) {
  const rows: { kind: "item" | "images"; items: Artifact[] }[] = [];
  let run: Artifact[] = [];
  const flush = () => {
    if (!run.length) return;
    rows.push({ kind: run.length === 1 ? "item" : "images", items: run });
    run = [];
  };
  for (const a of items) {
    if (a.kind !== "image") {
      flush();
      rows.push({ kind: "item", items: [a] });
      continue;
    }
    if (run.length && run[0].session_id !== a.session_id) flush();
    run.push(a);
  }
  flush();
  return rows;
}
function baselineRender(scope: "current" | "all", items: Artifact[]) {
  // 旧实现：每次 render 重新分组 + 对每个展开组重新 fold + 全量行一次性挂载。
  if (scope === "current") {
    const rows = baselineFold(items);
    return { groups: [] as ArtifactGroup[], rows, mounted: rows.length };
  }
  const groups: ArtifactGroup[] = [];
  if (scope === "all") {
    const by = new Map<string, ArtifactGroup>();
    for (const a of items) {
      const sid = a.session_id || "";
      let g = by.get(sid);
      if (!g) {
        g = { id: sid, title: sid.slice(0, 8), items: [] };
        by.set(sid, g);
      }
      g.items.push(a);
    }
    groups.push(...by.values());
  }
  const rows = groups.flatMap((g) => baselineFold(g.items));
  return { groups, rows, mounted: rows.length };
}

describe("foldImageRuns：连续图片折叠行为不变", () => {
  it("相邻同会话图片折成一行，非图片保持原位", () => {
    const items = [
      art({ id: "a", kind: "file" }),
      art({ id: "i1", kind: "image" }),
      art({ id: "i2", kind: "image" }),
      art({ id: "i3", kind: "image" }),
      art({ id: "b", kind: "doc" }),
      art({ id: "i4", kind: "image" }),
    ];
    const rows = foldImageRuns(items);
    expect(rows.map((r) => (r.kind === "item" ? r.item.id : `images:${r.items.length}`))).toEqual([
      "a",
      "images:3",
      "b",
      "i4",
    ]);
    const grp = rows[1];
    expect(grp.kind).toBe("images");
    if (grp.kind === "images") {
      expect(grp.key).toBe("images:s1:i1");
      expect(grp.items.map((x) => x.id)).toEqual(["i1", "i2", "i3"]);
    }
  });

  it("跨会话的图片不合并；单张图片仍是普通行", () => {
    const rows = foldImageRuns([
      art({ id: "i1", kind: "image", session_id: "s1" }),
      art({ id: "i2", kind: "image", session_id: "s2" }),
    ]);
    expect(rows.map((r) => r.kind)).toEqual(["item", "item"]);
  });

  it("269 张连续截图只占 1 行（原始场景）", () => {
    const shots = Array.from({ length: 269 }, (_, i) =>
      art({ id: `shot-${i}`, kind: "image", session_id: "sx" }),
    );
    const rows = foldImageRuns(shots);
    expect(rows).toHaveLength(1);
    expect(rows[0].kind).toBe("images");
  });
});

describe("groupArtifacts：分组顺序与标题", () => {
  it("按首次出现顺序分组（newest-first 保持），未归属垫底，标题取 session_title", () => {
    const items = [
      art({ id: "1", session_id: "b", session_title: "B 会话" }),
      art({ id: "2", session_id: "a", session_title: "A 会话" }),
      art({ id: "3", session_id: "b", session_title: "B 会话" }),
      art({ id: "4", session_id: "" }),
      art({ id: "5", session_id: null }),
    ];
    const groups = groupArtifacts(items, "all", "未归属");
    expect(groups.map((g) => g.id)).toEqual(["b", "a", UNGROUPED]);
    expect(groups[0].title).toBe("B 会话");
    expect(groups[0].items.map((x) => x.id)).toEqual(["1", "3"]);
    expect(groups[2].items.map((x) => x.id)).toEqual(["4", "5"]);
    expect(groups[2].title).toBe("未归属");
  });

  it("当前会话视图不分组", () => {
    expect(groupArtifacts([art({ id: "1" })], "current", "未归属")).toEqual([]);
  });
});

describe("按组缓存 + 折叠组跳过构造", () => {
  const groups = groupArtifacts(synthArtifacts(600), "all", "未归属");

  it("同一次数据内重复 buildEntries 复用同一 rows 数组（按组缓存）", () => {
    const cache = createGroupRowCache();
    const collapsed = new Set<string>();
    const a = buildEntries({ scope: "all", rows: [], groups, cache, collapsed });
    const rowsA = cache.rowsFor(groups[0]);
    const b = buildEntries({ scope: "all", rows: [], groups, cache, collapsed });
    expect(cache.rowsFor(groups[0])).toBe(rowsA);
    expect(a.length).toBe(b.length);
    expect(cache.size).toBe(groups.length);
  });

  it("折叠的组只出标题条目，不触发该组的 fold 构造", () => {
    const cache = createGroupRowCache();
    const collapsed = new Set([groups[1].id, groups[2].id]);
    const entries = buildEntries({ scope: "all", rows: [], groups, cache, collapsed });
    const headers = entries.filter((e) => e.kind === "header");
    expect(headers).toHaveLength(groups.length);
    expect((headers[1] as { collapsed: boolean }).collapsed).toBe(true);
    // 折叠组没有行条目
    expect(entries.some((e) => e.kind === "row" && e.groupId === groups[1].id)).toBe(false);
    // 缓存里只有展开的组（= 总组数 - 2），说明折叠组根本没算
    expect(cache.size).toBe(groups.length - 2);
    // 展开那组再算：折叠组行数恢复
    const expanded = buildEntries({ scope: "all", rows: [], groups, cache, collapsed: new Set() });
    expect(expanded.length).toBeGreaterThan(entries.length);
  });

  it("prune 丢弃已不存在的组", () => {
    const cache = createGroupRowCache();
    const collapsed = new Set<string>();
    buildEntries({ scope: "all", rows: [], groups, cache, collapsed });
    expect(cache.size).toBe(groups.length);
    cache.prune(new Set([groups[0].id]));
    expect(cache.size).toBe(1);
  });

  it("数据变化（新 items 数组）时缓存失效重算", () => {
    const cache = createGroupRowCache();
    const g1: ArtifactGroup = { id: "s", title: "s", items: [art({ id: "1", session_id: "s" })] };
    const r1 = cache.rowsFor(g1);
    const g2: ArtifactGroup = { ...g1, items: [...g1.items, art({ id: "2", session_id: "s" })] };
    const r2 = cache.rowsFor(g2);
    expect(r2).not.toBe(r1);
    expect(r2).toHaveLength(2);
  });
});

describe("分片挂载：首屏条目数 / 触底追加 / 边界", () => {
  it("mountLimit 夹紧到 [0, total]", () => {
    expect(mountLimit(1500, INITIAL_ENTRIES)).toBe(INITIAL_ENTRIES);
    expect(mountLimit(5, 60)).toBe(5);
    expect(mountLimit(0, 60)).toBe(0);
    expect(mountLimit(10, -3)).toBe(0);
  });

  it("growMounted 按片递增且不超过总数；已到末尾不再增长", () => {
    expect(growMounted(60, 1500)).toBe(60 + ENTRY_CHUNK);
    expect(growMounted(1490, 1500)).toBe(1500);
    expect(growMounted(1500, 1500)).toBe(1500);
  });

  it("1500 条合成产物：旧路径首屏挂 1500 行，新路径只挂 INITIAL_ENTRIES 条", () => {
    const items = synthArtifacts(1500);
    const baseline = baselineRender("current", items);
    const cache = createGroupRowCache();
    const entries = buildEntries({
      scope: "current",
      rows: foldImageRuns(items),
      groups: [],
      cache,
      collapsed: new Set(),
    });
    // 旧路径把全量行一次性挂载（1500 条产物折叠成 1125 行：图片段 12 张 → 1 行）
    expect(baseline.mounted).toBe(entries.length);
    expect(baseline.mounted).toBe(1125);
    expect(mountLimit(entries.length, INITIAL_ENTRIES)).toBe(INITIAL_ENTRIES);
  });

  it("展开图片组按片渲染：269 张首屏 40，逐次到 269", () => {
    const total = 269;
    expect(EXPANDED_IMAGE_CHUNK).toBe(40);
    let limit = EXPANDED_IMAGE_CHUNK;
    expect(mountLimit(total, limit)).toBe(40);
    const seen = [limit];
    while (limit < total) {
      limit = growExpandedImages(limit, total);
      seen.push(limit);
    }
    expect(seen[seen.length - 1]).toBe(total);
    expect(seen).toEqual([40, 80, 120, 160, 200, 240, 269]);
  });
});

describe("过滤仍对全量生效 + 定位末行", () => {
  const items = synthArtifacts(1500);

  it("过滤命中末位产物（不在首屏 60 条内也能被找到并挂载）", () => {
    const last = items[items.length - 1];
    // 过滤在全量 displayed 上打分，而不是已挂载的前 60 条
    const filtered = filterByText(items, last.name, (a) => `${a.name} ${a.kind ?? ""}`);
    expect(filtered.some((a) => a.id === last.id)).toBe(true);
    const entries = buildEntries({
      scope: "current",
      rows: foldImageRuns(filtered),
      groups: [],
      cache: createGroupRowCache(),
      collapsed: new Set(),
    });
    const idx = findEntryIndexForArtifact(entries, [last.id]);
    expect(idx).toBeGreaterThanOrEqual(0);
    expect(idx).toBeLessThan(INITIAL_ENTRIES);
    expect(mountLimit(entries.length, INITIAL_ENTRIES)).toBeGreaterThan(idx);
  });

  it("滚动追加到底后末行被挂载（定位末行）", () => {
    const entries = buildEntries({
      scope: "current",
      rows: foldImageRuns(items),
      groups: [],
      cache: createGroupRowCache(),
      collapsed: new Set(),
    });
    let mounted = INITIAL_ENTRIES;
    let rounds = 0;
    while (mounted < entries.length) {
      const next = growMounted(mounted, entries.length);
      expect(next).toBeGreaterThan(mounted);
      mounted = next;
      rounds += 1;
    }
    expect(mounted).toBe(entries.length);
    expect(rounds).toBe(Math.ceil((entries.length - INITIAL_ENTRIES) / ENTRY_CHUNK));
    expect(mounted - 1).toBe(entries.length - 1);
  });

  it("跳转定位：mountedFor 一次扩到目标条目 + 上下文", () => {
    const total = 1500;
    const target = 1200;
    const m = mountedFor(target, INITIAL_ENTRIES, total);
    expect(m).toBe(target + 1 + FLASH_CONTEXT);
    expect(m).toBeLessThanOrEqual(total);
    // 目标已在窗口内时不缩小
    expect(mountedFor(5, 200, total)).toBe(200);
    // 目标超出总数时夹紧
    expect(mountedFor(total - 1, INITIAL_ENTRIES, total)).toBe(total);
    // 找不到目标时保持原值
    expect(mountedFor(-1, 90, total)).toBe(90);
  });

  it("全部视图：定位折叠组里的产物 → 先给出要展开的组", () => {
    const groups = groupArtifacts(items, "all", "未归属");
    const last = items[items.length - 1];
    const gid = groupContainingArtifact(groups, [last.id]);
    expect(gid).toBe(last.session_id);
    const cache = createGroupRowCache();
    const collapsed = new Set(groups.map((g) => g.id));
    const entries = buildEntries({ scope: "all", rows: [], groups, cache, collapsed });
    // 全部折叠：找不到行条目（只有标题）
    expect(findEntryIndexForArtifact(entries, [last.id])).toBe(-1);
    // 展开该组后可定位
    const opened = buildEntries({
      scope: "all",
      rows: [],
      groups,
      cache,
      collapsed: new Set(groups.map((g) => g.id).filter((id) => id !== gid)),
    });
    const idx = findEntryIndexForArtifact(opened, [last.id]);
    expect(idx).toBeGreaterThan(0);
    expect(mountedFor(idx, INITIAL_ENTRIES, opened.length)).toBeGreaterThan(idx);
  });

  it("图片折叠行也能按成员 id 定位", () => {
    const shots = Array.from({ length: 30 }, (_, i) =>
      art({ id: `s-${i}`, kind: "image", session_id: "sx" }),
    );
    const entries = buildEntries({
      scope: "current",
      rows: foldImageRuns(shots),
      groups: [],
      cache: createGroupRowCache(),
      collapsed: new Set(),
    });
    expect(entries).toHaveLength(1);
    expect(findEntryIndexForArtifact(entries, ["s-17"])).toBe(0);
  });
});

describe("refsToFileIdMap：缩略图 ref → file id", () => {
  it("按 path 或 artifact_id 命中；远端产物跳过", () => {
    const files = [
      { id: "f1", path: "/tmp/a.png", artifact_id: null },
      { id: "f2", path: "/other", artifact_id: "a2" },
    ];
    const map = refsToFileIdMap(files, [
      art({ id: "a1", ref: "/tmp/a.png" }),
      art({ id: "a2", ref: "/tmp/missing.png" }),
      art({ id: "a3", ref: "/tmp/a.png", origin: "remote" }),
      art({ id: "a4", ref: "/tmp/none.png" }),
    ]);
    expect(map).toEqual({ "/tmp/a.png": "f1", "/tmp/missing.png": "f2" });
  });
});

describe("PERF-10E 合成基准（1500+ 条）", () => {
  const N = 1500;
  const items = synthArtifacts(N);

  it("折叠行总数一致，首屏限量挂载，全量过滤和末行定位可用", () => {
    const build = (data: Artifact[]) => {
      const groups = groupArtifacts(data, "all", "未归属");
      const entries = buildEntries({
        scope: "all", rows: [], groups, cache: createGroupRowCache(), collapsed: new Set(),
      });
      return { groups, entries };
    };
    const oldMounted = baselineRender("all", items).mounted;
    const { groups, entries } = build(items);
    const newMounted = mountLimit(entries.length, INITIAL_ENTRIES);
    const filtered = filterByText(items, "report-149", (a) => `${a.name} ${a.kind ?? ""}`);
    const lastIndex = findEntryIndexForArtifact(entries, [items[items.length - 1].id]);
    const lastMounted = mountedFor(lastIndex, INITIAL_ENTRIES, entries.length);
    const { entries: bigEntries } = build(synthArtifacts(5000));

    // 旧路径挂载全部行（折叠后 1125 条），新路径只挂首屏 60 条；
    // entries 还含 6 个分组标题（新路径的预算把它们一起算）。
    expect(oldMounted).toBe(entries.length - groups.length);
    expect(oldMounted).toBeGreaterThan(N / 2);
    expect(newMounted).toBe(INITIAL_ENTRIES);
    expect(filtered.some((a) => a.name === "report-149.md" || a.name.includes("report-149"))).toBe(true);
    // 定位末行：目标下标 > 首屏 60 条，mountedFor 一次把窗口扩到覆盖它
    expect(lastIndex).toBeGreaterThan(INITIAL_ENTRIES);
    expect(lastMounted).toBeGreaterThan(lastIndex);
    expect(lastMounted).toBeLessThanOrEqual(entries.length);
    // 5000 条规模首屏仍只挂 60 条
    expect(mountLimit(bigEntries.length, INITIAL_ENTRIES)).toBe(INITIAL_ENTRIES);
    expect(bigEntries.length).toBeGreaterThan(entries.length);
  });

  it.runIf(process.env.GINNO_ARTIFACTS_BENCH === "1")("合成基准对比冷、热路径耗时", () => {
    // ---- 旧路径：单次 render 的成本（每次 render 都这样）----
    // 预热后取 9 批中位数；墙钟只作诊断，不参与正确性判定。
    function medianMs(render: () => unknown) {
      const batch = 20;
      for (let i = 0; i < batch; i++) render();
      const samples = Array.from({ length: 9 }, () => {
        const start = performance.now();
        for (let i = 0; i < batch; i++) render();
        return (performance.now() - start) / batch;
      });
      return samples.sort((a, b) => a - b)[4];
    }
    const oldMounted = baselineRender("all", items).mounted;
    const oldPerRender = medianMs(() => baselineRender("all", items));

    // ---- 新路径：冷（数据变化后首算）----
    const cache = createGroupRowCache();
    const coldStart = performance.now();
    const groups = groupArtifacts(items, "all", "未归属");
    const entries = buildEntries({
      scope: "all",
      rows: [],
      groups,
      cache,
      collapsed: new Set(),
    });
    const coldMs = performance.now() - coldStart;
    const newMounted = mountLimit(entries.length, INITIAL_ENTRIES);

    // ---- 新路径：热（memo 命中，一次滚动/悬停引发的 render 只需 buildEntries）----
    const hotPerRender = medianMs(() =>
      buildEntries({ scope: "all", rows: [], groups, cache, collapsed: new Set() }),
    );

    // ---- 过滤（全量 1500）耗时：每键一次（冷 = 首次算拼音，热 = 拼音缓存命中）----
    const filterStart = performance.now();
    const filtered = filterByText(items, "report-149", (a) => `${a.name} ${a.kind ?? ""}`);
    const filterMs = performance.now() - filterStart;
    const filterWarmStart = performance.now();
    filterByText(items, "report-149", (a) => `${a.name} ${a.kind ?? ""}`);
    const filterWarmMs = performance.now() - filterWarmStart;

    // ---- 跳转定位（末行 / 中段行）：全量 entries 上找 id + 扩窗口 ----
    const lastItem = items[items.length - 1];
    const locateStart = performance.now();
    const lastIndex = findEntryIndexForArtifact(entries, [lastItem.id]);
    const lastMounted = mountedFor(lastIndex, INITIAL_ENTRIES, entries.length);
    const locateMs = performance.now() - locateStart;

    // ---- 5000 条规模下的冷算（线性增长验证）----
    const big = synthArtifacts(5000);
    const bigCache = createGroupRowCache();
    const bigStart = performance.now();
    const bigGroups = groupArtifacts(big, "all", "未归属");
    const bigEntries = buildEntries({ scope: "all", rows: [], groups: bigGroups, cache: bigCache, collapsed: new Set() });
    const bigColdMs = performance.now() - bigStart;

    // eslint-disable-next-line no-console
    console.log(
      JSON.stringify(
        {
          items: N,
          entries: entries.length,
          baselineMountedRows: oldMounted,
          mountedRows: newMounted,
          mountReduction: `${oldMounted} → ${newMounted}（-${(((oldMounted - newMounted) / oldMounted) * 100).toFixed(1)}%）`,
          baselinePerRenderMs: +oldPerRender.toFixed(3),
          newColdMs: +coldMs.toFixed(3),
          newHotPerRenderMs: +hotPerRender.toFixed(4),
          hotMinusBaselineMs: +(hotPerRender - oldPerRender).toFixed(4),
          filterMs: +filterMs.toFixed(3),
          filterWarmMs: +filterWarmMs.toFixed(3),
          filterHits: filtered.length,
          groups: groups.length,
          locateLastRowIndex: lastIndex,
          locateLastRowMountedTo: lastMounted,
          locateMs: +locateMs.toFixed(4),
          bigItems: 5000,
          bigEntries: bigEntries.length,
          bigMountedRows: mountLimit(bigEntries.length, INITIAL_ENTRIES),
          bigColdMs: +bigColdMs.toFixed(3),
        },
        null,
        2,
      ),
    );
  });
});
