"""Reverse links to saved answers and user-initiated web archives."""

from __future__ import annotations

import heapq
import re
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

from ginno_runtime import jsonx as json

from .. import paths
from ..session_meta import _session_meta_list
from ..tools.builtin import _path_rw_lock
from ..web.fetch import FetchError, fetch_page
from .config import load_knowledge_config
from .documents import create_page, vault_id, within
from .frontmatter import dump_frontmatter
from .injection import sanitize_for_memory


@lru_cache(maxsize=256)
def _cited_turns(file: Path, mtime_ns: int, size: int) -> tuple:
    """Cache only metadata, invalidated when a session appends a turn."""
    turns = {}
    try:
        with file.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("message_id"), str):
                    continue
                timestamp = row.get("ts")
                if not isinstance(timestamp, (int, float)) or not 0 <= timestamp < 253402300800:
                    continue
                sources = row.get("sources")
                if not isinstance(sources, list):
                    continue
                wiki = {
                    (source["vault_id"], source["identity"])
                    for source in sources
                    if isinstance(source, dict) and source.get("kind") == "wiki"
                    and source.get("status") in ("verified", "index_only")
                    and isinstance(source.get("vault_id"), str) and isinstance(source.get("identity"), str)
                }
                if wiki:
                    turns[row["message_id"]] = (timestamp, wiki)
    except OSError:
        return ()
    return tuple((mid, ts, refs) for mid, (ts, refs) in turns.items())


def citing_answers(corpus: str, relative_path: str, limit: int, offset: int) -> dict:
    """Scan persisted citation identities, including pre-feature transcript rows."""
    matches = []
    # The desktop session picker uses the default project index.
    for session in _session_meta_list("default"):
        sid = session.get("id") if isinstance(session, dict) else None
        if not isinstance(sid, str) or sid in ("", ".", "..") or Path(sid).name != sid:
            continue
        file = paths.session_files_dir("default", sid) / "turns.jsonl"
        try:
            file_stat = file.stat()
        except OSError:
            continue
        for mid, ts, refs in _cited_turns(file, file_stat.st_mtime_ns, file_stat.st_size):
            if (corpus, relative_path) in refs:
                matches.append((ts, sid, mid, session.get("title") or sid))
    page = heapq.nlargest(offset + limit, matches)[offset:]
    return {
        "ok": True,
        "total": len(matches),
        "answers": [
            {"session_id": sid, "message_id": mid, "title": title, "timestamp": ts}
            for ts, sid, mid, title in page
        ],
    }


def _archive_root() -> tuple[Path, Path] | None:
    cfg = load_knowledge_config()
    if not cfg.usable or not cfg.raw_dir:
        return None
    root = Path(cfg.vault_path).expanduser().resolve()
    raw = within(root, cfg.raw_dir)
    wiki = within(root, cfg.wiki_dir) if cfg.wiki_dir else None
    if not root.is_dir() or raw is None or raw == root:
        return None
    if wiki and (wiki.is_relative_to(raw) or raw.is_relative_to(wiki)):
        return None
    return root, raw


def archive_web_page(value: str) -> dict:
    try:
        url = urldefrag(value.strip()).url
        address = urlsplit(url)
        host = address.hostname
    except ValueError:
        return {"ok": False, "code": "invalid_url"}
    if not host or address.scheme not in ("https", "http") or address.username is not None or len(url) > 4096:
        return {"ok": False, "code": "invalid_url"}
    try:
        location = _archive_root()
        if location is None:
            return {"ok": False, "code": "raw_required"}
        root, raw = location
        domain = re.sub(r"[^a-z0-9.-]", "-", host.lower())[:80].strip(".-") or "web"
        page_name = address.path.rstrip("/").rsplit("/", 1)[-1].lower()
        slug = re.sub(r"[^a-z0-9]+", "-", page_name).strip("-")[:48] or "page"
        digest = sha256(url.encode()).hexdigest()[:20]
        target = raw / "web" / domain / f"{slug}-{digest}.md"

        def receipt(*, reused: bool, truncated: bool = False) -> dict:
            return {
                "ok": True, "page": target.relative_to(root).as_posix(), "vault_id": vault_id(root),
                "reused": reused, "truncated": truncated,
            }

        with _path_rw_lock(target).write_guard():
            if within(raw, target) != target:
                return {"ok": False, "code": "invalid_archive_path"}
            if target.is_file():
                return receipt(reused=True)
            try:
                fetched = fetch_page(url, max_chars=160_000)
            except FetchError:
                return {"ok": False, "code": "fetch_failed"}
            body = sanitize_for_memory(fetched["text"]).replace("\x00", "").strip()
            if not body:
                return {"ok": False, "code": "empty_page"}
            title = " ".join(fetched["title"].split())[:200] or host
            meta = dump_frontmatter({
                "title": title,
                "tags": ["web-archive"],
                "sources": [url],
                "source_url": fetched["final_url"],
                "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "truncated": fetched["truncated"],
            })
            # Avoid writing into a detached library or through a changed symlink
            # if the user switched the active vault during the fetch.
            if _archive_root() != location:
                return {"ok": False, "code": "vault_changed"}
            if within(raw, target) != target:
                return {"ok": False, "code": "invalid_archive_path"}
            # The archived body is extracted plaintext. Escape Markdown links,
            # images, HTML blocks, and fences that appeared literally in it.
            text = re.sub(r"([\\`\[\]<>])", r"\\\1", body)
            try:
                create_page(target, f"{meta}# {title}\n\n{text}\n")
            except FileExistsError:
                if within(raw, target) == target and target.is_file():
                    return receipt(reused=True)
                return {"ok": False, "code": "invalid_archive_path"}
            return receipt(reused=False, truncated=fetched["truncated"])
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "code": "archive_failed"}
