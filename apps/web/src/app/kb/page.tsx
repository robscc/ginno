"use client";

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";

import { apiErrorText } from "@/i18n/errorText";
import * as api from "@/lib/runtime";
import type {
  WikiDiscover,
  WikiPage,
  WikiRelatedItem,
  WikiSearchResult,
  WikiStats,
} from "@/lib/types";
import { BookOpen, FileText, RefreshCw, Search, Sparkles, Tag, Network } from "lucide-react";
import { SearchHit } from "@/components/kb/SearchHit";
import { LibraryImport } from "@/components/kb/LibraryImport";
import { WikiCompile } from "@/components/kb/WikiCompile";
import { GraphView } from "@/components/kb/GraphView";
import { PageViewer, type ViewTarget } from "@/components/kb/PageViewer";

type View = "search" | "all" | "discover" | "graph";

function TagPills({ tags }: { tags: string[] }) {
  if (!tags.length) return null;
  return (
    <span className="inline-flex flex-wrap gap-1">
      {tags.map((t) => (
        <span key={t} className="pill border border-line2 text-faint">
          <Tag className="mr-0.5 inline h-2.5 w-2.5" />
          {t}
        </span>
      ))}
    </span>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="rounded-xl border border-line bg-card p-4">
      <div className="mb-2 text-sm font-medium text-txt">{title}</div>
      {children}
    </div>
  );
}

function PairRow({ a, b, score, type }: { a: string; b: string; score: number; type?: string }) {
  return (
    <div className="flex items-center gap-2 py-1 text-sm">
      <span className="text-txt">{a}</span>
      <span className="text-faint">↔</span>
      <span className="text-txt">{b}</span>
      <span className="ml-auto text-xs font-semibold text-violet">{Math.round(score * 100)}%</span>
      {type && <span className="pill border border-line2 text-faint">{type}</span>}
    </div>
  );
}

export default function KnowledgeBasePage() {
  return <Suspense><KnowledgeWorkspace /></Suspense>;
}

function KnowledgeWorkspace() {
  // kb 域 catalog（messages/{en,zh-CN}/kb.json）。翻译函数命名 tKb：本文件多处
  // `.map((t) => …)` 回调形参会遮蔽 `t`（已知坑），域前缀名彻底避开。
  const tKb = useTranslations("kb");
  const router = useRouter();
  const params = useSearchParams();
  const [stats, setStats] = useState<WikiStats | null>(null);
  const [pages, setPages] = useState<WikiPage[]>([]);
  const [results, setResults] = useState<WikiSearchResult[]>([]);
  const [query, setQuery] = useState("");
  const [submittedQuery, setSubmittedQuery] = useState("");
  const latestSearch = useRef(0);
  const [searched, setSearched] = useState(false);
  const [view, setView] = useState<View>("all");
  // 「仅记忆来源」过滤：由全局记忆沉淀的页面（frontmatter type: memory）。
  const [onlyMemory, setOnlyMemory] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string>("");
  const [connError, setConnError] = useState<string>("");
  const [discover, setDiscover] = useState<WikiDiscover | null>(null);
  const [discoverError, setDiscoverError] = useState<string>("");
  const [relatedQuery, setRelatedQuery] = useState("");
  const [related, setRelated] = useState<WikiRelatedItem[] | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [compileOpen, setCompileOpen] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  const [openTarget, setOpenTarget] = useState<ViewTarget | null>(null);

  const [manageOpen, setManageOpen] = useState(false);
  const [selectedPath, setSelectedPath] = useState<string>();
  const workspace = useRef<HTMLDivElement>(null);
  const reader = useRef<HTMLDivElement>(null);
  const listPosition = useRef(0);
  const opener = useRef<HTMLElement | SVGElement | null>(null);
  const fromSession = params.get("fromSession");
  const configured = !!stats?.ok;

  function openReader(target: ViewTarget, fromReader = false) {
    if (!openTarget) {
      listPosition.current = workspace.current?.scrollTop ?? 0;
      opener.current = document.activeElement as HTMLElement | SVGElement | null;
    }
    window.history.replaceState({ ...window.history.state, kbReader: {
      vault: stats?.vault_id, target, view, query: submittedQuery, scroll: listPosition.current,
    } }, "");
    if (!fromReader) setSelectedPath(target.path);
    setOpenTarget(target);
  }

  useEffect(() => {
    if (openTarget && window.matchMedia("(max-width: 1023px)").matches) {
      workspace.current?.scrollTo(0, 0);
      reader.current?.focus({ preventScroll: true });
    }
  }, [openTarget]);

  function openSession(id: string, messageId?: string) {
    window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id, messageId } }));
  }

  function closeReader() {
    if (fromSession) { openSession(fromSession); return; }
    window.history.replaceState({ ...window.history.state, kbReader: null }, "");
    setOpenTarget(null);
    if (params.has("page")) router.replace("/kb", { scroll: false });
    requestAnimationFrame(() => {
      if (workspace.current && window.matchMedia("(max-width: 1023px)").matches)
        workspace.current.scrollTop = listPosition.current;
      if (opener.current?.isConnected) opener.current.focus({ preventScroll: true });
    });
  }

  const backLabel = tKb(fromSession ? "viewer.backChat" : view === "graph" ? "viewer.backGraph" : "viewer.backResults");

  // 相对时间（原模块级 timeAgo 迁入组件：文案走 kb.time catalog）。
  function timeAgo(ts?: number): string {
    if (!ts) return tKb("time.never");
    const s = Math.floor(Date.now() / 1000 - ts);
    if (s < 60) return tKb("time.seconds", { n: s });
    if (s < 3600) return tKb("time.minutes", { n: Math.floor(s / 60) });
    if (s < 86400) return tKb("time.hours", { n: Math.floor(s / 3600) });
    return tKb("time.days", { n: Math.floor(s / 86400) });
  }

  const loadAll = useCallback(async () => {
    try {
      const [st, pg] = await Promise.all([api.kbWikiStats(), api.kbWikiList()]);
      setStats(st);
      if (pg.ok) setPages(pg.pages);
      setConnError("");
    } catch {
      setConnError(tKb("error.notConnected"));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (view === "discover" && configured) {
      setDiscover(null);
      setDiscoverError("");
      setRelated(null);
      api
        .kbWikiDiscover()
        .then((d) => {
          if (d.ok) setDiscover(d);
          else setDiscoverError(tKb("discover.loadFailed"));
        })
        .catch(() => setDiscoverError(tKb("discover.notConnected")));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view, configured]);

  async function onSearch(value = query) {
    const q = value.trim();
    if (!q) return;
    const sequence = ++latestSearch.current;
    setBusy(true);
    setNote("");
    try {
      const tag = q.startsWith("tag:") ? q.slice(4).trim() : "";
      const result = tag ? await api.kbWikiSearchByTag(tag) : await api.kbWikiSearch(q);
      if (sequence !== latestSearch.current) return;
      if (result.ok) {
        setSubmittedQuery(q);
        setResults(result.results);
        setSearched(true);
        setView("search");
      } else {
        setNote(apiErrorText(result.error) || tKb("search.failed"));
      }
    } catch {
      if (sequence === latestSearch.current) setNote(tKb("search.failedNoRuntime"));
    } finally {
      if (sequence === latestSearch.current) setBusy(false);
    }
  }

  const deepPage = params.get("page");
  const deepVault = params.get("vault");
  const deepTitle = params.get("title");
  const deepQuery = params.get("q");
  const deepDraft = params.get("draft") === "1";
  useEffect(() => {
    if (deepPage) setOpenTarget({ path: deepPage, vault: deepVault || undefined,
      title: deepTitle || undefined, reference: true, draft: deepDraft });
    else if (configured && deepQuery) {
      setOpenTarget(null);
      setQuery(deepQuery);
      void onSearch(deepQuery);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deepPage, deepVault, deepTitle, deepDraft, deepQuery, configured]);

  useEffect(() => {
    if (!configured || deepPage || deepQuery) return;
    const entry = window.history.state?.kbReader;
    if (!entry?.target || !stats?.vault_id || entry.vault !== stats.vault_id) return;
    listPosition.current = entry.scroll || 0;
    setView(entry.view);
    setSelectedPath(entry.target.path);
    setOpenTarget(entry.target);
    if (entry.view === "search" && entry.query) {
      setQuery(entry.query);
      void onSearch(entry.query);
    }
    // Only restore on entry to the library, not when the reader is closed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [configured, stats?.vault_id, deepPage, deepQuery]);

  function findSource(value: string) {
    setOpenTarget(null);
    setQuery(value);
    void onSearch(value);
    requestAnimationFrame(() => searchInput.current?.focus());
  }

  async function onReindex() {
    setBusy(true);
    setNote("");
    try {
      const r = await api.kbWikiReindex();
      if (r.ok) {
        await loadAll();
        setNote(tKb("reindex.done", { count: r.indexed }));
      } else {
        setNote(tKb("reindex.failed"));
      }
    } catch {
      setNote(tKb("reindex.failedNoRuntime"));
    } finally {
      setBusy(false);
    }
  }

  async function onRelated() {
    if (!relatedQuery.trim()) return;
    try {
      const r = await api.kbWikiRelated(relatedQuery.trim());
      setRelated(r.ok ? r.related : []);
    } catch {
      setRelated([]);
      setNote(tKb("discover.relatedFailedNoRuntime"));
    }
  }

  // Open a wikilink target: resolve to an existing page (by path or title) or
  // fall back to a create-stub when the note doesn't exist yet.
  function openByRef(t: string, fromReader = false) {
    const lp = t.toLowerCase();
    const hit = pages.find((p) => p.path.toLowerCase() === lp) || pages.find((p) => p.title.toLowerCase() === lp);
    openReader(hit ? { path: hit.path } : { title: t }, fromReader);
  }

  const tabs: { id: View; label: string; icon?: typeof Network }[] = [
    { id: "search", label: tKb("tabs.searchResults", { count: results.length }) },
    { id: "all", label: tKb("tabs.allPages", { count: pages.length }) },
    { id: "discover", label: tKb("tabs.discover") },
    { id: "graph", label: tKb("tabs.graph", { count: pages.length }), icon: Network },
  ];

  return (
    <div ref={workspace} className="min-h-0 min-w-0 flex-1 overflow-y-auto px-4 py-5 lg:px-8 lg:py-7">
      <div className={openTarget ? "hidden lg:block" : ""}>
      {/* header */}
      <div className="flex items-center gap-2">
        <BookOpen className="h-5 w-5 text-violet" />
        <h2 className="text-lg font-semibold text-txt">{tKb("title")}</h2>
        {configured && (
          <div className="relative ml-auto flex flex-wrap items-center gap-2">
            <button type="button" aria-expanded={manageOpen}
              onClick={() => { setManageOpen(!manageOpen); setCompileOpen(false); setImportOpen(false); }}
              className="min-h-8 rounded-lg border border-line px-3 text-xs text-muted hover:text-txt">
              {tKb("actions.manage")}
            </button>
            <WikiCompile key={stats?.vault_id || stats?.vault_path} open={compileOpen}
              onToggle={() => { setCompileOpen(!compileOpen); setImportOpen(false); setManageOpen(false); }}
              onPublished={loadAll} onPage={path => { openReader({ path }); setCompileOpen(false); }} />
          </div>
        )}
      </div>
      {!configured && <p className="mt-1 text-sm text-muted">{tKb("subtitle")}</p>}
      {fromSession && !openTarget && <button type="button" className="mt-2 text-sm text-violet underline" onClick={() => openSession(fromSession)}>{tKb("viewer.backChat")}</button>}
      {note && <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-violet" role="status">
        {note}
        {configured && <button type="button" onClick={() => searchInput.current?.focus()} className="underline">{tKb("import.findMaterials")}</button>}
      </div>}
      {connError && (
        <div className="mt-2 rounded-lg border border-red/40 bg-red/10 px-3 py-2 text-xs text-red">{connError}</div>
      )}

      {configured && manageOpen && <section aria-label={tKb("actions.manage")} className="mt-3 rounded-xl border border-line p-3">
        <div className="flex flex-wrap gap-3 text-sm">
          <button type="button" aria-expanded={importOpen} onClick={() => setImportOpen(!importOpen)} className="text-violet underline">{tKb("import.changeFolder")}</button>
          <button type="button" onClick={onReindex} disabled={busy} className="flex items-center gap-1 text-muted">
            <RefreshCw className="h-3.5 w-3.5" />{tKb("actions.reindex")}
          </button>
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-faint">
            <span className="pill border border-line2 text-muted">{tKb("stats.pages", { count: stats?.total_pages ?? 0 })}</span>
            <span className="pill border border-line2 text-muted">{tKb("stats.links", { count: stats?.total_links ?? 0 })}</span>
            <span className="pill border border-line2 text-muted">{tKb("stats.tags", { count: stats?.total_tags ?? 0 })}</span>
            <span className="pill border border-line2 text-muted">{tKb("stats.indexed", { time: timeAgo(stats?.last_indexed) })}</span>
            <span className="pill border border-line2 break-all text-faint">{stats?.vault_path}</span>
          </div>
      </section>}
      {((stats !== null && !configured) || importOpen) && (
        <LibraryImport initialPath={stats?.vault_path} onCancel={configured ? () => setImportOpen(false) : undefined}
          onImported={count => {
            window.history.replaceState({ ...window.history.state, kbReader: null }, "");
            latestSearch.current++;
            setBusy(false);
            setManageOpen(false);
            setImportOpen(false);
            setSelectedPath(undefined);
            setOpenTarget(null);
            setQuery("");
            setResults([]);
            setSearched(false);
            setView("all");
            setNote(tKb("import.imported", { count }));
            void loadAll();
          }} />
      )}

      {configured && (
        <>
          {/* search */}
          <div className="mt-4 flex max-w-2xl gap-2">
            <div className="relative flex-1">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint" />
              <input
                ref={searchInput}
                aria-label={tKb("search.button")}
                className="field w-full pl-9"
                placeholder={tKb("search.placeholder")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && void onSearch()}
              />
            </div>
            <button
              onClick={() => void onSearch()}
              disabled={busy || !query.trim()}
              className="rounded-lg bg-violet px-4 text-sm font-medium text-white hover:opacity-90 disabled:opacity-40"
            >
              {tKb("search.button")}
            </button>
          </div>

          {/* tag cloud */}
          {!!stats?.unique_tags?.length && (
            <details className="mt-2 max-w-2xl text-xs text-muted">
              <summary className="w-fit cursor-pointer">{tKb("search.filterTags")}</summary>
              <div className="mt-2 flex flex-wrap gap-1.5">
              {stats.unique_tags.slice(0, 20).map((t) => (
                <button
                  key={t}
                  onClick={() => { const value = `tag:${t}`; setQuery(value); void onSearch(value); }}
                  className="pill border border-line text-faint hover:border-line2 hover:text-muted"
                >
                  #{t}
                </button>
              ))}
              </div>
            </details>
          )}

          {/* tabs */}
          <div className="mt-4 flex flex-wrap gap-1 border-b border-line">
            {tabs.map((t) => {
              const Ic = t.icon;
              return (
                <button
                  key={t.id}
                  aria-pressed={view === t.id}
                  onClick={() => setView(t.id)}
                  className={`flex items-center gap-1 px-3 py-2 text-sm font-medium transition-colors ${
                    view === t.id ? "border-b-2 border-violet text-txt" : "text-muted hover:text-txt"
                  }`}
                >
                  {Ic && <Ic className="h-3.5 w-3.5" />}
                  {t.label}
                </button>
              );
            })}
          </div>

        </>
      )}
      </div>
      {(configured || openTarget?.reference) && (
        <>
          <div className={`grid min-w-0 grid-cols-1 gap-4 ${openTarget ? "lg:mt-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,0.9fr)]" : "mt-4"}`}>
            <div className={`min-w-0 space-y-3 ${openTarget ? "hidden lg:block" : ""} ${!configured ? "!hidden" : ""}`}>
              {view === "graph" && (
                <GraphView key={stats?.vault_id} pages={pages} selected={selectedPath} onSelect={(p) => openReader({ path: p })} />
              )}

              {view === "search" &&
                (searched ? (
                  results.length === 0 ? (
                    <div className="space-y-2 text-sm text-muted"><p>{tKb("search.noResults")}</p>
                      <button className="text-violet underline" onClick={() => { setQuery(""); setView("all"); searchInput.current?.focus(); }}>{tKb("search.browseAll")}</button>
                    </div>
                  ) : (
                    results.map(hit => <SearchHit key={hit.path} hit={hit} query={submittedQuery}
                      selected={selectedPath === hit.path} onOpen={() => openReader({ path: hit.path })} />)
                  )
                ) : (
                  <div className="text-sm text-faint">{tKb("search.startHint")}</div>
                ))}

              {view === "all" &&
                (pages.length === 0 ? (
                  <div className="text-sm text-faint">{tKb("all.empty")}</div>
                ) : (
                  <>
                    {pages.some((p) => p.type === "memory") && (
                      <button
                        onClick={() => setOnlyMemory((v) => !v)}
                        className={`pill border text-[11px] ${
                          onlyMemory
                            ? "border-violet/60 bg-violet/20 text-violet"
                            : "border-line2 text-faint hover:text-txt"
                        }`}
                      >
                        {tKb("all.memoryOnly")}
                      </button>
                    )}
                  <div className="overflow-hidden rounded-xl border border-line">
                    {pages.filter((p) => !onlyMemory || p.type === "memory").map((p, i) => (
                      <button
                        key={i}
                        onClick={() => openReader({ path: p.path })}
                        aria-current={selectedPath === p.path || undefined}
                        className={`flex w-full items-center gap-2 px-3 py-2 text-left transition-all hover:translate-x-0.5 hover:bg-card2/50 ${
                          selectedPath === p.path ? "bg-card2/60 shadow-[inset_2px_0_0_0_#8b5cf6]" : ""
                        }`}
                      >
                        <FileText className="h-4 w-4 shrink-0 text-muted" />
                        <span className="truncate text-sm text-txt">{p.title}</span>
                        {p.type === "memory" && (
                          <span
                            className="pill border border-violet/40 bg-violet/10 text-violet"
                            title={tKb("all.memoryPillTitle")}
                          >
                            {tKb("all.memoryPill")}
                          </span>
                        )}
                        <TagPills tags={p.tags} />
                        <span className="ml-auto truncate text-[11px] text-faint">{p.path}</span>
                      </button>
                    ))}
                  </div>
                  </>
                ))}

              {view === "discover" &&
                (discover ? (
                  <>
                    <div className="flex items-center gap-2 text-xs text-faint">
                      <Sparkles className="h-3.5 w-3.5 text-violet" />
                      {tKb("discover.summary", {
                        pages: discover.stats?.pages ?? 0,
                        edges: discover.stats?.edges ?? 0,
                      })}
                    </div>
                    <Section title={tKb("discover.relatedTitle")}>
                      <div className="flex gap-2">
                        <input
                          className="field flex-1"
                          placeholder={tKb("discover.relatedPlaceholder")}
                          value={relatedQuery}
                          onChange={(e) => setRelatedQuery(e.target.value)}
                          onKeyDown={(e) => e.key === "Enter" && onRelated()}
                        />
                        <button
                          onClick={onRelated}
                          className="rounded-lg border border-line2 px-3 text-xs text-muted hover:text-txt"
                        >
                          {tKb("discover.relatedButton")}
                        </button>
                      </div>
                      {related &&
                        (related.length === 0 ? (
                          <div className="mt-2 text-xs text-faint">{tKb("discover.noRelated")}</div>
                        ) : (
                          <div className="mt-2">
                            {related.map((r, i) => (
                              <PairRow key={i} a={relatedQuery} b={r.title} score={r.score} type={r.type} />
                            ))}
                          </div>
                        ))}
                    </Section>
                    <Section title={tKb("discover.strongTitle", { count: discover.strong.length })}>
                      {discover.strong.length === 0 ? (
                        <div className="text-xs text-faint">{tKb("discover.none")}</div>
                      ) : (
                        discover.strong.map((p, i) => <PairRow key={i} a={p.a} b={p.b} score={p.score} type={p.type} />)
                      )}
                    </Section>
                    <Section title={tKb("discover.clustersTitle", { count: discover.clusters.length })}>
                      {discover.clusters.length === 0 ? (
                        <div className="text-xs text-faint">{tKb("discover.noClusters")}</div>
                      ) : (
                        discover.clusters.map((c, i) => (
                          <div key={i} className="py-1">
                            <div className="text-sm text-txt">
                              {c.label} <span className="text-faint">{tKb("discover.density", { density: c.density })}</span>
                            </div>
                            <div className="mt-0.5 flex flex-wrap gap-1">
                              {c.members.map((m) => (
                                <span key={m} className="pill border border-line2 text-faint">
                                  {m}
                                </span>
                              ))}
                            </div>
                          </div>
                        ))
                      )}
                    </Section>
                    <Section title={tKb("discover.mergeTitle", { count: discover.merge_candidates.length })}>
                      {discover.merge_candidates.length === 0 ? (
                        <div className="text-xs text-faint">{tKb("discover.none")}</div>
                      ) : (
                        discover.merge_candidates.map((p, i) => <PairRow key={i} a={p.a} b={p.b} score={p.score} />)
                      )}
                    </Section>
                    <Section title={tKb("discover.orphanTitle", { count: discover.isolated.length })}>
                      {discover.isolated.length === 0 ? (
                        <div className="text-xs text-faint">{tKb("discover.none")}</div>
                      ) : (
                        <div className="flex flex-wrap gap-1">
                          {discover.isolated.map((t) => (
                            <button
                              key={t}
                              onClick={() => openByRef(t)}
                              className="pill border border-line2 text-faint hover:border-line2 hover:text-muted"
                            >
                              {t}
                            </button>
                          ))}
                        </div>
                      )}
                    </Section>
                  </>
                ) : discoverError ? (
                  <div className="text-sm text-red">{discoverError}</div>
                ) : (
                  <div className="text-sm text-faint">{tKb("discover.loading")}</div>
                ))}
            </div>

            {/* right inspector: preview / edit / create */}
            {openTarget && <div ref={reader} tabIndex={-1} className="h-[calc(100dvh-3rem)] min-w-0 lg:sticky lg:top-2 lg:h-[78vh]">
              <PageViewer
                target={openTarget}
                onNavigate={ref => openByRef(ref, true)}
                onSaved={loadAll}
                onClose={closeReader}
                backLabel={backLabel}
                onShowGraph={view !== "graph" && pages.some(p => p.path === openTarget.path) ? () => {
                  setSelectedPath(openTarget.path);
                  setOpenTarget(null);
                  setView("graph");
                  window.history.replaceState({ ...window.history.state, kbReader: null }, "");
                  workspace.current?.scrollTo(0, 0);
                } : undefined}
                onFind={findSource}
                onOpenSession={openSession}
              />
            </div>}
          </div>
        </>
      )}
    </div>
  );
}
