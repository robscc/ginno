"""Bounded in-process skill metadata cache (PERF-01).

Why this exists: every graph node (``graph._skill_extra_allow`` /
``sticky_skill_allowed``) and every turn-start snapshot re-reads the skill
tiers to decide which skills are visible. Parsing each ``SKILL.md`` frontmatter
with YAML on every scan dominated that hot path (72 synthetic ~5KB skills ≈
7 ms per full scan; one node could scan the whole catalog a dozen times).

The cache keeps **immutable metadata only** — frontmatter, never instruction
bodies — and invalidates by path and file version:

* ``meta`` — one frontmatter parse per ``(path, version)`` where the version is
  ``(ino, mtime_ns, ctime_ns, size)`` of ``SKILL.md``. Any add / delete /
  rewrite misses on the next scan. ``include_body=True`` reads are never
  cached: bodies always come fresh from disk (and only after authorisation).
* ``entries`` — the parsed catalog (templates) of one loader configuration,
  keyed by a lightweight enumeration signature of every tier root and session
  mount (path + file version of each ``SKILL.md``). Every lookup re-enumerates
  (scandir + stat, no parsing), so external changes are noticed immediately;
  a hit only reuses the parsed metadata. Callers materialise fresh mutable
  ``Skill`` instances from the templates — no ``Skill`` instance is shared
  across calls or requests.

No TTL, no filesystem watchers: an external change is picked up by the next
enumeration validation — at latest the next turn. When the skill integrity
gate is enabled the loader bypasses this cache entirely (the whole-directory
digest must be recomputed on every scan; a ``SKILL.md`` stat is never a
substitute for it).
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Bounds: a skill catalog is small (tens of skills) but tests and long-lived
# processes can touch many temp homes; keep every table strictly bounded.
META_CACHE_MAX = 4096
ENTRIES_CACHE_MAX = 64

_lock = threading.RLock()
_generation = 0

# path string -> (file version, SkillMeta | None)
_meta: OrderedDict[str, tuple[tuple[int, int, int, int], "SkillMeta | None"]] = OrderedDict()

# loader config key -> (enumeration signature, generation, templates)
_entries: OrderedDict[tuple, tuple[tuple, int, tuple]] = OrderedDict()

@dataclass(frozen=True)
class SkillMeta:
    """Immutable SKILL.md frontmatter. Never contains the instruction body."""

    name: Any
    description: Any
    trigger: Any
    allowed_tools: Any
    todo_provider: str
    sticky: bool
    background: bool
    version: str


def file_version(p: Path) -> tuple[int, int, int, int]:
    """Version of a skill document: changes on rewrite, replace or retarget."""
    st = os.stat(p)
    return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def version_or_none(p: Path | str) -> tuple[int, int, int, int] | None:
    try:
        return file_version(Path(p))
    except OSError:
        return None


def generation() -> int:
    with _lock:
        return _generation


def invalidate() -> None:
    """Drop every validated catalog; live turns must re-validate their next scan."""
    global _generation
    with _lock:
        _generation += 1
        _entries.clear()


# --------------------------------------------------------------------------- #
# metadata (frontmatter) cache
# --------------------------------------------------------------------------- #
def meta_lookup(key: str, version: tuple[int, int, int, int]) -> tuple[bool, SkillMeta | None]:
    with _lock:
        hit = _meta.get(key)
        if hit is None or hit[0] != version:
            return False, None
        _meta.move_to_end(key)
        return True, hit[1]


def meta_store(key: str, version: tuple[int, int, int, int], meta: SkillMeta | None) -> None:
    with _lock:
        _meta[key] = (version, meta)
        _meta.move_to_end(key)
        while len(_meta) > META_CACHE_MAX:
            _meta.popitem(last=False)


# --------------------------------------------------------------------------- #
# validated catalog (entries) cache
# --------------------------------------------------------------------------- #
def entries_get(key: tuple) -> tuple[tuple, int, tuple] | None:
    with _lock:
        hit = _entries.get(key)
        if hit is None:
            return None
        _entries.move_to_end(key)
        return hit


def entries_put(key: tuple, signature: tuple, gen: int, templates: tuple) -> None:
    with _lock:
        if gen != _generation:
            return  # invalidated while we were scanning: never store a stale catalog
        _entries[key] = (signature, gen, templates)
        _entries.move_to_end(key)
        while len(_entries) > ENTRIES_CACHE_MAX:
            _entries.popitem(last=False)


def clear() -> None:
    """Test helper: reset every table (not part of the runtime contract)."""
    global _generation
    with _lock:
        _generation += 1
        _meta.clear()
        _entries.clear()
