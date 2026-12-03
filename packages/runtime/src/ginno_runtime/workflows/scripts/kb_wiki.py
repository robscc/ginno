"""Inventory and publish Wiki drafts produced by the system workflow."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from pathlib import Path

from ... import jsonx as json, paths
from ...atomic_json import write_json, write_text
from ...knowledge import frontmatter as fm
from ...knowledge import maintenance
from ...knowledge.config import load_knowledge_config
from ...knowledge.documents import create_page, vault_id, within
from ...knowledge.indexer import INDEX_EXTENSIONS, SKIP_DIRS, reset_indexers
from ...tools.builtin import _path_rw_lock

_MAX_FILES = 50
_LOCK = threading.Lock()
_SLUG_RE = re.compile(r'[<>:"/\\|?*%\x00-\x1f]')


def _slug(name: str) -> str:
    s = _SLUG_RE.sub("", name or "")
    s = re.sub(r"-+", "-", s.strip().replace(" ", "-")).strip("-").lower()
    return (s or "untitled")[:80]


def _load_ledger() -> dict:
    try:
        value = json.loads((paths.knowledge_dir() / "wiki-inventory.json").read_bytes())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_ledger(ledger: dict) -> None:
    path = paths.knowledge_dir() / "wiki-inventory.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, ledger)


def _layout() -> tuple[Path, Path, Path]:
    cfg = load_knowledge_config()
    vault = Path(cfg.vault_path).expanduser().resolve()
    raw = within(vault, cfg.raw_dir) if cfg.raw_dir else None
    wiki = within(vault, cfg.wiki_dir) if cfg.wiki_dir else None
    if (not cfg.usable or not vault.is_dir() or raw is None or wiki is None
            or not raw.is_dir() or raw.is_relative_to(wiki) or wiki.is_relative_to(raw)):
        raise ValueError("Set separate Raw and Wiki directories before compiling.")
    return vault, raw, wiki


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _page_checksum(page: Path) -> str | None:
    try:
        return _checksum(page.read_bytes())
    except FileNotFoundError:
        return None


def _owned_page(path: Path, source: str) -> bool:
    if not path.is_file():
        return False
    meta, _ = fm.split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    return fm._as_list(meta.get("sources")) == [source]


def _managed_page(vault: Path, wiki: Path, rel: str, title: str, old: dict) -> Path:
    saved = within(wiki, vault / old["page"]) if isinstance(old.get("page"), str) else None
    if saved is not None and saved.suffix.lower() in INDEX_EXTENSIONS:
        return saved
    # Adopt an existing old-style page only if its frontmatter records this
    # original. Two Raw files with the same title get different stable paths.
    legacy = wiki / f"{_slug(str(old.get('title') or title))}.md"
    if len(legacy.name.encode()) <= 255 and not legacy.is_symlink() and _owned_page(legacy, rel):
        return legacy
    return wiki / f"{_slug(title)[:45]}-{_checksum(rel.encode())[:12]}.md"


def kb_wiki_inventory(args: dict) -> dict:
    vault, raw, wiki = _layout()
    corpus = vault_id(vault)
    ledger = _load_ledger()
    by_vault = ledger.get(corpus) or {}
    only = args.get("only")
    wanted = set(only) if isinstance(only, list) and all(isinstance(rel, str) for rel in only) else None
    files: list[dict] = []
    raw_total = 0
    for parent, dirs, names in os.walk(raw):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            path = Path(parent) / name
            if path.suffix.lower() not in INDEX_EXTENSIONS or name == "INDEX.md" or path.is_symlink():
                continue
            raw_total += 1
            rel = path.relative_to(vault).as_posix()
            if wanted is not None and rel not in wanted:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                files.append({"path": str(path), "rel": rel, "title": path.stem, "reason": "unreadable"})
                continue
            meta, body = fm.split_frontmatter(data.decode("utf-8", errors="replace"))
            title = str(meta.get("title") or "").strip() or fm.extract_title(body) or path.stem
            old = by_vault.get(rel) or ledger.get(rel) or {}
            checksum = _checksum(data)
            page = _managed_page(vault, wiki, rel, title, old)
            page_checksum = _page_checksum(page) if not page.is_symlink() else None
            if page_checksum:
                page_meta, _ = fm.split_frontmatter(page.read_text(encoding="utf-8", errors="replace"))
                if rel in fm._as_list(page_meta.get("sources")) and checksum in (old.get("checksum"), page_meta.get("ginno_source_revision")):
                    continue
            reason = "changed" if old else "new"
            if old.get("checksum") == checksum:
                reason = "missing_page"
            files.append({"path": str(path), "rel": rel, "title": title, "reason": reason,
                          "page": page.relative_to(vault).as_posix(), "checksum": checksum,
                          "page_checksum": page_checksum})
    plan = {"files": files[:_MAX_FILES], "pending": len(files), "raw_total": raw_total,
            "wiki_dir": wiki.relative_to(vault).as_posix(), "raw_dir": raw.relative_to(vault).as_posix(),
            "vault": str(vault), "vault_id": corpus}
    return {**plan, "plan": plan, "compiled": []}


def _publish(vault: Path, raw: Path, wiki: Path, doc: dict, draft: dict, previous: dict) -> dict:
    rel = doc["rel"]
    source = within(raw, vault / rel)
    page = within(wiki, vault / doc["page"])
    if source is None or page is None or page != vault / doc["page"] or not source.is_file():
        raise ValueError("document_path_changed")
    checksum = _checksum(source.read_bytes())
    if checksum != doc["checksum"]:
        raise ValueError("source_changed")
    text = draft.get("markdown")
    if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
        raise ValueError("invalid_draft")
    meta, body = fm.split_frontmatter(text.strip())
    if not body.strip():
        raise ValueError("invalid_draft")
    meta["title"] = str(meta.get("title") or "").strip() or doc["title"]
    meta["sources"] = [rel]
    meta["ginno_source_revision"] = checksum
    published = fm.dump_frontmatter(meta) + body.strip() + "\n"
    with _path_rw_lock(page).write_guard():
        current = _page_checksum(page)
        if current != doc["page_checksum"] or (current is not None and not _owned_page(page, rel)):
            raise ValueError("page_changed")
        if current and previous.get("output_checksum") not in (None, current):
            raise ValueError("page_changed")
        if current is None:
            create_page(page, published)
        else:
            write_text(page, published, preserve_mode=True)
    return {"checksum": checksum, "page": doc["page"], "title": meta["title"],
            "output_checksum": _checksum(published.encode()), "ts": time.time()}


def kb_wiki_finalize(args: dict) -> dict:
    vault, raw, wiki = _layout()
    plan = args.get("plan")
    corpus = vault_id(vault)
    if not isinstance(plan, dict):
        # Stored workflow versions may still pass only the legacy doc/page list.
        # Keep their normal receipt without creating or overwriting any page.
        return _legacy_finalize(vault, wiki, args.get("compiled") or [])
    if plan.get("vault_id") != corpus or (vault / plan.get("raw_dir", "")) != raw or (vault / plan.get("wiki_dir", "")) != wiki:
        raise ValueError("The configured library or compile directories changed during this run.")
    files = plan.get("files") or []
    drafts = args.get("compiled") or []
    written: list[dict] = []
    failed: list[dict] = []
    with _LOCK:
        ledger = _load_ledger()
        by_vault = ledger.setdefault(corpus, {})
        for i, doc in enumerate(files):
            rel = doc["rel"]
            try:
                if doc["reason"] == "unreadable":
                    raise ValueError("source_unreadable")
                draft = drafts[i] if i < len(drafts) else None
                if not isinstance(draft, dict) or draft.get("doc") != rel:
                    raise ValueError("draft_missing")
                previous = by_vault.get(rel) or {}
                # A retried finalize or a concurrent run already committed
                # this exact original. A user edit still wins over regeneration.
                saved = within(wiki, vault / previous.get("page", ""))
                if previous.get("checksum") != doc["checksum"] or saved is None or not saved.is_file():
                    previous = _publish(vault, raw, wiki, doc, draft, previous)
                    by_vault[rel] = previous
                    _save_ledger(ledger)
                written.append({"doc": rel, "page": previous["page"]})
            except (OSError, ValueError) as exc:
                failed.append({"doc": rel, "reason": str(exc) if isinstance(exc, ValueError) else "write_failed"})
        index = maintenance.update_index(vault, wiki.relative_to(vault).as_posix()) if written else None
        if written:
            reset_indexers()
            from ...knowledge.association import reset_engines

            reset_engines()
    report = {"marked": [item["doc"] for item in written], "written": written, "failed": failed,
              "remaining": max(0, int(plan.get("pending", 0)) - len(files)),
              "index": index, "indexed": index["pages"] if index else 0,
              "broken": maintenance.lint_links(vault, wiki.relative_to(vault).as_posix()) if written else []}
    return {**report, "report": report}


def compiled_page(vault: Path, source: str, version: str, wiki_dir: str) -> str | None:
    wiki = within(vault, wiki_dir) if wiki_dir else None
    if wiki is None:
        return None
    ledger = _load_ledger()
    entry = (ledger.get(vault_id(vault)) or {}).get(source) or {}
    if entry.get("checksum") != version or not isinstance(entry.get("page"), str):
        return None
    path = within(wiki, vault / entry["page"])
    return entry["page"] if path is not None and _owned_page(path, source) else None


def _legacy_finalize(vault: Path, wiki: Path, compiled: list) -> dict:
    marked = []
    with _LOCK:
        ledger = _load_ledger()
        by_vault = ledger.setdefault(vault_id(vault), {})
        for item in compiled:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("doc") or "")
            source = within(vault, rel)
            page = wiki / f"{_slug(str(item.get('page') or ''))}.md"
            if source and source.is_file() and not page.is_symlink() and _owned_page(page, rel):
                by_vault[rel] = {"checksum": _checksum(source.read_bytes()), "page": page.relative_to(vault).as_posix()}
                marked.append(rel)
        if marked:
            _save_ledger(ledger)
    index = maintenance.update_index(vault, wiki.relative_to(vault).as_posix()) if marked else None
    report = {"marked": marked, "indexed": index["pages"] if index else 0,
              "broken": maintenance.lint_links(vault, wiki.relative_to(vault).as_posix()) if marked else []}
    return {**report, "report": report}


def kb_wiki_lint(args: dict) -> dict:
    vault, _, wiki = _layout()
    return {"broken": maintenance.lint_links(vault, wiki.relative_to(vault).as_posix())}
