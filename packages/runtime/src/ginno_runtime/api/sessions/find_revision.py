"""Bounded process-local proof that a full search projection is unchanged."""

import os
from collections import OrderedDict
from threading import Lock

from ...checkpoint_log import existing_checkpoint_path
from ...history_index_db import _enabled
from ...history_index_rows import _dep_paths, _source_sig
from ...lang import current_locale
from ...server_shared import _RUNNING_TURNS
from ...session_meta import _find_meta
from .history import _digest

_LIMIT = 128
_cache: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()
_lock = Lock()


def stamp(slug: str, sid: str) -> str | None:
    """Run in the I/O pool. Never cache a missing or unstable source."""
    if not _enabled():
        return None
    try:
        path = existing_checkpoint_path(slug, sid)
        if not path or sid in _RUNNING_TURNS:
            return None
        meta, project = _find_meta(sid) or ({}, None)
        if project != slug:
            return None
        deps, _ = _dep_paths(slug, sid, [])
        stats = []
        for _, dep in deps:
            try:
                st = os.stat(dep)
            except FileNotFoundError:
                stats.append(None)
            else:
                stats.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        source = _source_sig(path)
        if not source:
            return None
        return _digest([source, path.stat().st_ctime_ns, stats, current_locale(),
                        meta.get("agent_id"), meta.get("workspace"), meta.get("last_error")])
    except Exception:  # An optional optimization must never break history reads.
        return None


def matches(slug: str, sid: str, version: str, revision: str) -> bool:
    key = (slug, sid)
    with _lock:
        if _cache.get(key) != (version, revision):
            return False
        _cache.move_to_end(key)
        return True


def remember(slug: str, sid: str, before: str, revision: str) -> None:
    if stamp(slug, sid) != before:
        return
    key = (slug, sid)
    with _lock:
        _cache[key] = (before, revision)
        _cache.move_to_end(key)
        if len(_cache) > _LIMIT:
            _cache.popitem(last=False)
