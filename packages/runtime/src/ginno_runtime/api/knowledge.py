"""Knowledge base endpoints: MCP-server vault search + LLMWiki.

The LLMWiki half keeps an in-memory vault index + retrieval over an Obsidian
vault (knowledge-and-wiki-design.md).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from ginno_runtime import jsonx as json

from .. import paths
from ..atomic_json import write_text
from .. import server_shared as shared
from ..knowledge import usage as _wiki_usage
from ..knowledge.association import get_engine as _get_kb_engine
from ..knowledge.association import reset_engines as _reset_kb_engines
from ..knowledge.config import load_knowledge_config as _load_kb_cfg
from ..knowledge.config import update_knowledge_config
from ..knowledge.documents import create_page, read_page, vault_id, within
from ..knowledge.frontmatter import split_frontmatter
from ..knowledge.indexer import INDEX_EXTENSIONS, SKIP_DIRS, WikiIndexer, reset_indexers
from ..knowledge.indexer import get_indexer as _get_kb_indexer
from ..tools.builtin import _path_rw_lock
from ..knowledge.retriever import WikiRetriever as _WikiRetriever
from ..knowledge.semantic import (
    get_semantic_index as _get_kb_semantic,
)
from ..knowledge.semantic import (
    reset_semantic as _reset_kb_semantic,
)
from ..lang import t

router = APIRouter()
_log = logging.getLogger(__name__)


# ---- MCP-server backed search/list -----------------------------------------


@router.get("/api/kb/servers")
async def kb_servers_endpoint() -> list[dict]:
    if not shared._mcp:
        return []
    return [
        {"name": n, "tools": [t.name for t in live.tools]}
        for n, live in shared._mcp._live.items()
    ]


def _server_roots(name: str) -> list[str]:
    """Best-effort root path(s) for a server, read from mcp.json (the filesystem
    server takes its allowed directory as a positional arg)."""
    p = paths.mcp_config_path()
    if not p.exists():
        return []
    try:
        cfg = json.loads(p.read_text() or "{}")
    except json.JSONDecodeError:
        return []
    srv = (cfg.get("mcpServers") or {}).get(name, {}) or {}
    return [a for a in (srv.get("args") or []) if isinstance(a, str) and a.startswith("/")]


async def _kb_call_one(live, tool_name: str, args: dict) -> list[str]:
    out: list[str] = []
    # live 可能因服务未连上而在 _live 里缺席（调用方 .get() 出 None），
    # 先判 None 再访问属性，避免 'NoneType' object has no attribute 'session'
    if live is None or not live.session or not any(t.name == tool_name for t in live.tools):
        return out
    try:
        res = await live.session.call_tool(tool_name, args)
        for c in getattr(res, "content", []) or []:
            t = getattr(c, "text", None)
            if t:
                out.append(t)
    except Exception:
        pass
    return out


async def _kb_call(tool_name: str, args: dict) -> list[str]:
    out: list[str] = []
    if not shared._mcp:
        return out
    for live in shared._mcp._live.values():
        out.extend(await _kb_call_one(live, tool_name, args))
    return out


@router.get("/api/kb/search")
async def kb_search_endpoint(q: str = "") -> dict:
    if not q or not shared._mcp:
        return {"q": q, "results": []}
    results: list[str] = []
    for name, live in shared._mcp._live.items():
        for root in _server_roots(name) or [""]:
            results.extend(await _kb_call_one(live, "search_files", {"path": root, "pattern": q}))
    return {"q": q, "results": results}


@router.get("/api/kb/list")
async def kb_list_endpoint(path: str = "") -> dict:
    if not shared._mcp:
        return {"path": path, "results": []}
    results: list[str] = []
    for name, live in shared._mcp._live.items():
        roots = [path] if path else (_server_roots(name) or [""])
        for root in roots:
            r = await _kb_call_one(live, "list_directory", {"path": root}) or await _kb_call_one(
                live, "directory_tree", {"path": root}
            )
            results.extend(r)
    return {"path": path, "results": results}


# ---- knowledge base / LLMWiki (in-memory vault index + retrieval) ----


def _kb_not_configured(extra: dict | None = None) -> dict:
    return {"ok": False, "error": "knowledge not configured", **(extra or {})}


def _kb_indexer(cfg):
    """Shared indexer over the whole vault minus the raw sources dir and system
    dirs (``SKIP_DIRS`` such as ``.obsidian``). Finished notes anywhere in the
    vault (e.g. a ``股市/`` folder) are searchable and visible; ``raw_dir`` holds
    compile-sources that surface through their compiled wiki pages instead. An
    empty ``raw_dir`` excludes nothing extra. (The compiler's INDEX/association
    graph deliberately stays scoped to ``wiki_dir`` — see compiler.py.)"""
    return _get_kb_indexer(
        cfg.vault_path,
        cfg.rescan_interval_s,
        exclude_dirs=[cfg.raw_dir] if cfg.raw_dir else None,
    )


def _detect_wiki_layout(vault) -> dict:
    """Find a `<namespace>/Wiki` (or a root `Wiki`) layout in *vault*."""

    def _sister(ns_dir, name):
        d = (ns_dir / name) if ns_dir else (vault / name)
        return d.relative_to(vault).as_posix() if d.is_dir() and not d.is_symlink() and d.resolve().is_relative_to(vault) else ""

    root_wiki = vault / "Wiki"
    if root_wiki.is_dir():
        ns_dir = None
        namespace = ""
    else:
        ns_dir = None
        namespace = ""
        for child in sorted(vault.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                if (child / "Wiki").is_dir():
                    ns_dir = child
                    namespace = child.name
                    break
    wiki_dir = _sister(ns_dir, "Wiki")
    return {
        "namespace": namespace,
        "wiki_dir": wiki_dir,
        "raw_dir": _sister(ns_dir, "Raw"),
        "research_dir": _sister(ns_dir, "Research"),
        "memory_dir": _sister(ns_dir, "Memory"),
        "todo_dir": _sister(ns_dir, "Todo"),
    }


def _import_candidate(path: str) -> tuple[dict, WikiIndexer]:
    vault = Path(path).expanduser().resolve(strict=True)
    if not vault.is_dir():
        raise NotADirectoryError(vault)
    layout = _detect_wiki_layout(vault)
    idx = WikiIndexer(vault, exclude_dirs=[layout["raw_dir"]] if layout["raw_dir"] else None)
    idx.scan(strict=True)
    return layout, idx


@router.get("/api/kb/wiki/probe")
def kb_wiki_probe(path: str = "") -> dict:
    """Preview the same index scope that Import will activate."""
    if not path.strip():
        return {"ok": False, "error": "path required"}
    try:
        layout, idx = _import_candidate(path)
        vault = idx.vault_root
        raw_abs = vault / layout["raw_dir"] if layout["raw_dir"] else None
        wiki_abs = vault / layout["wiki_dir"] if layout["wiki_dir"] else None
        formats: dict[str, int] = {}
        raw_pages = wiki_pages = total_md = 0
        for parent, dirs, names in os.walk(vault):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            folder = Path(parent)
            for name in names:
                ext = Path(name).suffix.lower()
                path_on_disk = within(vault, folder / name)
                if path_on_disk is None:
                    continue
                if ext in INDEX_EXTENSIONS:
                    total_md += 1
                    raw_pages += int(raw_abs is not None and path_on_disk.is_relative_to(raw_abs))
                    wiki_pages += int(wiki_abs is not None and path_on_disk.is_relative_to(wiki_abs))
                else:
                    label = ext or "(none)"
                    formats[label] = formats.get(label, 0) + 1
    except (OSError, ValueError, RuntimeError) as e:
        return {"ok": False, "error": str(e)}
    cfg = _load_kb_cfg()
    return {
        "ok": True,
        "vault_path": str(vault),
        "detected": layout,
        "wiki_pages": wiki_pages if wiki_abs else total_md,
        "raw_pages": raw_pages,
        "has_index": bool(wiki_abs and (wiki_abs / "INDEX.md").is_file()),
        "total_md": total_md,
        "indexed_pages": len(idx.get_entries()),
        "skipped_formats": formats,
        "auto_inject": cfg.auto_inject if cfg.vault_path else False,
    }


@router.post("/api/kb/wiki/import")
def kb_wiki_import(data: dict) -> dict:
    path = data.get("path")
    if not isinstance(path, str) or not path.strip():
        return {"ok": False, "error": "path required"}
    try:
        layout, idx = _import_candidate(path)
        patch = {"enabled": True, "vault_path": str(idx.vault_root),
                 **{key: layout[key] for key in ("wiki_dir", "raw_dir", "research_dir")}}
        if isinstance(data.get("auto_inject"), bool):
            patch["auto_inject"] = data["auto_inject"]
        update_knowledge_config(patch, importing=True)
    except (OSError, ValueError, RuntimeError) as e:
        _log.warning("wiki_import_failed: %s", e)
        return {"ok": False, "error": str(e)}
    _reset_wiki_caches()
    _maybe_build_semantic(_load_kb_cfg())
    return {"ok": True, "indexed": len(idx.get_entries()), "vault_path": str(idx.vault_root)}


def _search_excerpt(root: Path, relative_path: str, terms: list[str]) -> str:
    """Read only the displayed hits; keep prompt snippets and ranking unchanged."""
    try:
        path = within(root, relative_path)
        if path is None:
            return ""
        with path.open(encoding="utf-8", errors="replace") as file:
            raw = file.read(128 * 1024)
    except (OSError, RuntimeError):
        return ""
    _, body = split_frontmatter(raw)
    lines = [line.strip() for line in body.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    for term in terms:
        for line in lines:
            at = line.lower().find(term.lower())
            if at >= 0:
                start = max(0, at - 60)
                end = start + 200
                return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
    return ""


@router.get("/api/kb/wiki/search")
def kb_wiki_search(q: str = "", tag: str = "") -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"results": []})
    idx = _kb_indexer(cfg)
    entries = idx.get_entries()
    ret = _WikiRetriever(entries)
    if tag:
        results = ret.search_by_tag(tag)
    else:
        results = ret.retrieve(
            q,
            top_k=10,
            min_score=0.2,
            semantic=_get_kb_semantic(cfg, entries),
            semantic_weight=cfg.semantic_weight,
            citation_bonuses=_wiki_usage.ranking_bonuses(cfg, entries),
        )
    rows = []
    for hit in results:
        row = hit.to_dict()
        if q.strip() and not tag:
            words = set()
            for field in hit.matched_terms:
                kind, _, value = field.partition(":")
                if kind in {"title", "summary", "tag"} and len(value) > 1:
                    words.add(value)
            longest = sorted(words, key=lambda word: (-len(word), word))[:8]
            row["excerpt"] = _search_excerpt(idx.vault_root, hit.entry.relative_path, [q.strip(), *longest])
        rows.append(row)
    return {"ok": True, "q": q, "tag": tag, "results": rows}


@router.get("/api/kb/wiki/list")
async def kb_wiki_list() -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"pages": []})
    idx = _kb_indexer(cfg)
    pages = [
        {
            "title": e.title,
            "path": e.relative_path,
            "tags": e.tags,
            "links": e.links,
            "modified": e.modified,
            "type": e.type,
            "confidence": e.confidence,
        }
        for e in idx.get_entries()
    ]
    return {"ok": True, "pages": pages, "vault_id": vault_id(cfg.vault_path)}


@router.get("/api/kb/wiki/stats")
async def kb_wiki_stats() -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    idx = _kb_indexer(cfg)
    entries = idx.get_entries()
    by_dir: dict[str, int] = {}
    for e in entries:
        top = e.relative_path.split("/", 1)[0] if "/" in e.relative_path else "(root)"
        by_dir[top] = by_dir.get(top, 0) + 1
    tag_counts: dict[str, int] = {}
    for e in entries:
        for t in e.tags:
            tag_counts[t] = tag_counts.get(t, 0) + 1
    unique_tags = sorted(tag_counts, key=lambda t: (-tag_counts[t], t))[:30]
    # Citation usage aggregates (citations-design.md §5.9) — the ledger lives
    # even when citations are disabled (counts simply stop growing).
    try:
        from ..knowledge import usage as kb_usage

        citation_stats = kb_usage.summary()
    except Exception:
        citation_stats = {}
    return {
        "ok": True,
        "vault_path": cfg.vault_path,
        "vault_id": vault_id(cfg.vault_path),
        "auto_inject": cfg.auto_inject,
        "total_pages": len(entries),
        "pages_by_dir": by_dir,
        "total_links": sum(len(e.links) for e in entries),
        "total_tags": len(tag_counts),
        "unique_tags": unique_tags,
        "last_indexed": idx.last_full_scan,
        "citations": citation_stats,
    }


@router.get("/api/kb/wiki/citations")
def kb_wiki_citations(path: str, vault: str, limit: int = Query(15, ge=1, le=50), offset: int = Query(0, ge=0)) -> dict:
    from ..knowledge.citation_management import citing_answers

    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"answers": []})
    root = Path(cfg.vault_path).expanduser().resolve()
    if vault != vault_id(root):
        return {"ok": False, "code": "vault_changed", "answers": []}
    try:
        page = within(root, path)
    except (OSError, RuntimeError, ValueError):
        page = None
    if page is None or page.suffix.lower() not in INDEX_EXTENSIONS:
        return {"ok": False, "code": "invalid_page", "answers": []}
    return citing_answers(vault, page.relative_to(root).as_posix(), limit, offset)


@router.post("/api/kb/wiki/archive-web")
def kb_wiki_archive_web(data: dict) -> dict:
    from ..knowledge.citation_management import archive_web_page

    url = data.get("url")
    if not isinstance(url, str):
        return {"ok": False, "code": "invalid_url"}
    return archive_web_page(url)


@router.get("/api/kb/wiki/usage")
async def kb_wiki_usage(sort: str = "cited", limit: int = 20) -> dict:
    """Per-page citation usage ledger (citations-design.md §6.1).

    ``sort`` ∈ cited | injected | rate; rows carry injected/cited counts,
    citation_rate and last-use attribution for the KB page / Discover.
    """
    try:
        from ..knowledge import usage as kb_usage

        return {"ok": True, "rows": kb_usage.top(sort, limit)}
    except Exception as e:  # ledger missing/corrupt — never break the KB page
        return {"ok": False, "error": str(e), "rows": []}


@router.post("/api/kb/wiki/usage/reset")
async def kb_wiki_usage_reset() -> dict:
    """Clear the citation usage ledger (operational; UI asks for confirm)."""
    try:
        from ..knowledge import usage as kb_usage

        kb_usage.reset()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/api/kb/wiki/web-usage")
async def kb_web_usage() -> dict:
    """Web search telemetry: per-engine search/cite rates + top cited domains
    (citations-design.md §4.6). Feeds the Settings web block + KB Discover."""
    try:
        from ..knowledge import web_usage

        return {"ok": True, **web_usage.summary()}
    except Exception as e:
        return {"ok": False, "error": str(e), "engines": [], "top_domains": []}


def _vault_resolve(cfg, rel: str):
    return within(Path(cfg.vault_path).expanduser().resolve(), rel)


@router.get("/api/kb/wiki/page")
def kb_wiki_page(path: str = "", title: str = "", vault: str = "") -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    root = Path(cfg.vault_path).expanduser().resolve()
    if vault and vault_id(root) != vault:
        return {"ok": False, "code": "vault_changed", "error": "knowledge vault changed"}
    try:
        p = within(root, path) if path else None
        if not path and title:
            entry = _kb_indexer(cfg).find_by_title(title)
            if entry:
                p = within(root, entry.path)
        if p is not None and p.is_file() and p.suffix.lower() in INDEX_EXTENSIONS:
            page = read_page(root, p)
            if page.get("source_session") or page.get("source_url"):
                from ..workflows.scripts.kb_wiki import compiled_page

                page["compiled_page"] = compiled_page(root, page["path"], page["version"], cfg.wiki_dir)
            return page
    except (OSError, RuntimeError, ValueError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "exists": False, "path": path, "title": title or Path(path).stem,
            "vault_id": vault_id(root), "tags": [], "links": [], "raw": ""}


def _save_page(data: dict, *, new: bool) -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    root = Path(cfg.vault_path).expanduser().resolve()
    rel, raw = data.get("path"), data.get("raw", "")
    expected = data.get("if_version")
    if not isinstance(rel, str) or Path(rel).suffix.lower() not in INDEX_EXTENSIONS:
        return {"ok": False, "error": "path must be a .md file"}
    if not isinstance(raw, str):
        return {"ok": False, "error": "raw must be a string"}
    try:
        p = within(root, rel)
        if p is None or p.suffix.lower() not in INDEX_EXTENSIONS:
            return {"ok": False, "error": "path outside vault"}
        with _path_rw_lock(p).write_guard():
            if data.get("vault") and vault_id(_load_kb_cfg().vault_path) != data["vault"]:
                raise HTTPException(409, detail={"ok": False, "code": "vault_changed", "error": "knowledge vault changed"})
            if new:
                create_page(p, raw)
            else:
                if expected is not None:
                    current = read_page(root, p) if p.is_file() else None
                    if current is None or current["version"] != expected:
                        raise HTTPException(409, detail={"ok": False, "code": "edit_conflict",
                                                         "error": "wiki page changed", "current": current})
                p.parent.mkdir(parents=True, exist_ok=True)
                write_text(p, raw, preserve_mode=True)
            page = read_page(root, p)
    except FileExistsError:
        return {"ok": False, "error": "already exists"}
    except (OSError, RuntimeError, ValueError) as e:
        return {"ok": False, "error": str(e)}
    _kb_refresh(cfg)
    _maybe_build_semantic(cfg)
    return {"ok": True, "path": rel, "page": page}


@router.put("/api/kb/wiki/page")
def kb_wiki_page_put(data: dict) -> dict:
    return _save_page(data, new=False)


@router.post("/api/kb/wiki/page")
def kb_wiki_page_post(data: dict) -> dict:
    return _save_page(data, new=True)


# ---- promote memory → KB (quality gate 3) ----------------------------------
# Distilled memory sections are promoted into the vault's landing zone
# (`<namespace>/Memory/`, knowledge-and-wiki-design.md §3.1) so they become
# searchable/injectable knowledge. The compiler never touches that dir
# (compiler.py), retrieval indexes it (whole vault minus raw_dir), and every
# write goes through an explicit user-confirmed apply — never automatically.


def _memory_landing_dir(cfg) -> str:
    """Vault-relative landing zone: sibling ``Memory`` of the configured wiki
    namespace (``Ginno/Wiki`` → ``Ginno/Memory``; root wiki → ``Memory``)."""
    wiki_dir = (cfg.wiki_dir or "").strip("/")
    ns = wiki_dir.split("/", 1)[0] if "/" in wiki_dir else ""
    return f"{ns}/Memory" if ns else "Memory"


def _promote_slug(title: str) -> str:
    import re as _re

    s = _re.sub(r"[^\w一-鿿-]+", "-", title.strip(), flags=_re.UNICODE).strip("-")
    return s or "memory"


@router.post("/api/kb/wiki/promote/preview")
def kb_wiki_promote_preview(data: dict) -> dict:
    """Gate 3 preview (no LLM — fast and free): dedup-check the candidate text
    against the vault, then draft the page (frontmatter + landing path) for
    user confirmation. ``suggestion`` is ``merge`` when a near-duplicate page
    exists (≥0.75, the discover merge-candidate precedent)."""
    from ..knowledge.frontmatter import dump_frontmatter as _dump_fm
    from ..memory import sanitize_for_memory

    def _iso_now() -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    text = str((data or {}).get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "text required"}
    title = str((data or {}).get("title") or "").strip()
    if not title:
        first = next(
            (ln.strip().lstrip("#-* ").strip() for ln in text.splitlines() if ln.strip()),
            t("Memory", "记忆"),
        )
        title = first[:40]

    idx = _kb_indexer(cfg)
    entries = idx.get_entries()
    similar: list[dict] = []
    try:
        results = _WikiRetriever(entries).retrieve(
            text,
            top_k=3,
            min_score=0.3,
            semantic=_get_kb_semantic(cfg, entries),
            semantic_weight=cfg.semantic_weight,
        )
        similar = [
            {
                "title": r.entry.title,
                "path": r.entry.relative_path,
                "score": round(r.score, 3),
            }
            for r in results
        ]
    except Exception:
        pass  # dedup gate degrades to create — never block promotion
    suggestion = "create"
    merge_target = None
    # Retriever scores saturate: title(+0.3) and summary(+0.15) each count once
    # per query, so ≥0.5 means BOTH fields matched the candidate text — a
    # strong duplicate signal (tag matches push it higher still).
    if similar and similar[0]["score"] >= 0.5:
        suggestion = "merge"
        merge_target = similar[0]

    body = sanitize_for_memory(text)
    meta = {
        "title": title,
        "date": _iso_now(),
        "type": "memory",
        "confidence": "medium",
        "tags": ["memory"],
        "sources": ["ginno://memory"],
    }
    raw = _dump_fm(meta) + f"# {title}\n\n{body}\n"

    landing = _memory_landing_dir(cfg)
    slug = _promote_slug(title)
    rel = f"{landing}/{slug}.md"
    n = 1
    resolved = _vault_resolve(cfg, rel)
    while resolved is not None and resolved.exists():
        n += 1
        rel = f"{landing}/{slug}-{n}.md"
        resolved = _vault_resolve(cfg, rel)
    return {
        "ok": True,
        "suggestion": suggestion,
        "merge_target": merge_target,
        "similar": similar,
        "draft": {"path": rel, "raw": raw, "title": title},
    }


@router.post("/api/kb/wiki/promote/apply")
def kb_wiki_promote_apply(data: dict) -> dict:
    """Write the confirmed promoted page into the vault landing zone, refresh
    the index (the page becomes searchable/injectable immediately), and
    optionally remove the promoted lines from MEMORY.md."""
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    rel = str((data or {}).get("path") or "")
    raw = (data or {}).get("raw") or ""
    if not rel or not rel.lower().endswith((".md", ".markdown")):
        return {"ok": False, "error": "path must be a .md file"}
    p = _vault_resolve(cfg, rel)
    if p is None:
        return {"ok": False, "error": "path outside vault"}
    if p.exists():
        return {"ok": False, "error": "already exists"}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if isinstance(raw, str) else "", encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": str(e)}
    _kb_refresh(cfg)
    _maybe_build_semantic(cfg)

    removed = 0
    remove_lines = (data or {}).get("remove_from_memory") or []
    if isinstance(remove_lines, list) and remove_lines:
        from ..memory import remove_memory_lines

        try:
            removed = remove_memory_lines([str(x) for x in remove_lines])
        except Exception:
            removed = 0

    async def _notify() -> None:
        await shared._push_global_event("kb.changed", {})
        await shared._push_global_event("memory.changed", {"draft": False})

    shared.spawn_bg(_notify())
    return {"ok": True, "path": rel, "removed_from_memory": removed}


@router.post("/api/kb/wiki/index")
def kb_wiki_index() -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    idx = _kb_indexer(cfg)
    n = idx.scan()
    _maybe_build_semantic(cfg)
    return {"ok": True, "indexed": n, "tags": idx.get_all_tags()}


def _kb_refresh(cfg) -> None:
    """Force the shared indexer to rescan and drop the cached association graph."""
    _kb_indexer(cfg).scan()
    _reset_kb_engines()


def _maybe_build_semantic(cfg) -> None:
    """Encode wiki pages into the semantic index after a reindex (no-op
    unless ``use_semantic`` is on). Failures are swallowed → lexical fallback."""
    if not getattr(cfg, "use_semantic", False):
        return
    try:
        _get_kb_semantic(cfg, _kb_indexer(cfg).get_entries(), build=True)
    except Exception:  # noqa: BLE001
        pass


@router.get("/api/kb/wiki/compile")
def kb_wiki_compile(run_id: str = "") -> dict:
    if run_id:
        if len(run_id) != 10 or any(char not in "0123456789abcdef" for char in run_id):
            return {"ok": False, "error": "unknown compile run"}
        from ..checkpointer import FileCheckpointer
        from ..workflows.store import get_run

        run = get_run(run_id)
        if not run or run.get("workflow_id") != "wiki-compile":
            return {"ok": False, "error": "unknown compile run"}
        result = {"ok": True, "status": run.get("status"), "error": run.get("error")}
        if run.get("status") == "done":
            state = FileCheckpointer("default").get_tuple({"configurable": {"thread_id": run_id}})
            if state:
                context = state.checkpoint.get("channel_values", {}).get("context") or {}
                result["report"] = context.get("report")
        return result
    from ..workflows.scripts.kb_wiki import kb_wiki_inventory

    try:
        plan = kb_wiki_inventory({})["plan"]
    except (OSError, ValueError) as error:
        return {"ok": False, "error": str(error)}
    return {"ok": True, "raw_dir": plan["raw_dir"], "wiki_dir": plan["wiki_dir"],
            "pending": plan["pending"], "files": [{"path": f["rel"], "reason": f["reason"]} for f in plan["files"]]}


@router.get("/api/kb/wiki/related")
def kb_wiki_related(title: str = "", top_k: int = 10) -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"related": [], "clusters": []})
    idx = _kb_indexer(cfg)
    return {"ok": True, **_get_kb_engine(idx).find_related(title, top_k=top_k)}


@router.get("/api/kb/wiki/discover")
def kb_wiki_discover() -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured()
    idx = _kb_indexer(cfg)
    return {"ok": True, **_get_kb_engine(idx).discover()}


@router.get("/api/kb/wiki/orphans")
def kb_wiki_orphans() -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"pages": []})
    idx = _kb_indexer(cfg)
    pages = [{"title": e.title, "path": e.relative_path, "tags": e.tags} for e in idx.get_orphans()]
    return {"ok": True, "pages": pages}


@router.get("/api/kb/wiki/backlinks")
def kb_wiki_backlinks(title: str = "") -> dict:
    cfg = _load_kb_cfg()
    if not cfg.usable:
        return _kb_not_configured({"backlinks": []})
    idx = _kb_indexer(cfg)
    bl = idx.get_backlinks(title)
    return {"ok": True, "title": title, "backlinks": bl, "count": len(bl)}


def _reset_wiki_caches() -> None:
    reset_indexers()
    _reset_kb_engines()
    _reset_kb_semantic()


@router.put("/api/kb/wiki/config")
async def kb_wiki_put_config(data: dict) -> dict:
    from dataclasses import asdict

    update_knowledge_config(data)
    _reset_wiki_caches()
    try:
        from ..memory import expire_stale_drafts

        expire_stale_drafts()
    except Exception:
        _log.exception("draft sweep after config save failed (continuing)")
    return {"ok": True, "config": asdict(_load_kb_cfg())}
