"""Memory pool: append-only buffer of sanitized assistant turns.

Each turn's assistant text (after sanitization) is appended as a JSON line to
`~/.ginno/memory/pool/<timestamp>.jsonl`. The summarizer reads all pool files,
merges with existing MEMORY.md via LLM, writes back, then clears the pool.
"""

from __future__ import annotations

import re
import secrets
import time
from pathlib import Path
from threading import Lock
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths
from ..atomic_json import write_text
from ..knowledge.injection import _INJECTION_PATTERNS as _CANONICAL_PATTERNS

_POOL_LOCK = Lock()

# Patterns to strip from captured text (injection defense). Start from the
# canonical wrapper list (shared with knowledge/injection.py so the retrieval
# and capture sanitize paths never drift), then add the prose phrasing that
# only matters on the capture path.
_INJECTION_PATTERNS = list(_CANONICAL_PATTERNS) + [
    re.compile(r"ignore\s+(previous|all)\s+instructions", re.IGNORECASE),
]


def sanitize_for_memory(text: str) -> str:
    """Strip injection-like patterns before storing in pool."""
    out = text
    for rx in _INJECTION_PATTERNS:
        out = rx.sub("", out)
    return out.strip()


def _pool_dir() -> Path:
    d = paths.memory_pool_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def append_to_pool(
    session_id: str, agent_id: str | None, text: str, cited: bool = False, *, tags: list[str] | None = None,
) -> bool:
    """Append a sanitized assistant turn to the pool.

    ``cited`` marks turns whose citations were verified against registered
    sources — a quality signal the distiller weights when extracting knowledge
    (evidence over hearsay).
    """
    sanitized = sanitize_for_memory(text)
    if not sanitized:
        return False
    with _POOL_LOCK:
        entry = {
            "session_id": session_id,
            "agent_id": agent_id,
            "timestamp": time.time(),
            "content": sanitized,
            "cited": cited,
        }
        if tags:
            entry["tags"] = tags
        pool_file = _pool_dir() / f"{time.time_ns()}-{secrets.token_hex(8)}.jsonl"
        write_text(pool_file, json.dumps(entry, ensure_ascii=False) + "\n", replace=False)
        return True


def read_pool() -> list[dict[str, Any]]:
    """Read all pool entries (sorted by timestamp)."""
    entries: list[dict[str, Any]] = []
    with _POOL_LOCK:
        pool_dir = paths.memory_pool_dir()
        if not pool_dir.exists():
            return entries
        for f in sorted(pool_dir.glob("*.jsonl")):
            try:
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        entry = json.loads(line)
                        if isinstance(entry, dict) and isinstance(entry.get("timestamp", 0), (int, float)):
                            entries.append(entry)
            except (json.JSONDecodeError, OSError):
                continue
    return sorted(entries, key=lambda entry: float(entry.get("timestamp") or 0))


def clear_pool(before_ts: float | None = None) -> None:
    """Delete pool files after summarization.

    With ``before_ts`` (the draft's pool cutoff), only entries captured at or
    before that timestamp are removed — turns that arrived while the draft was
    pending review survive and distill next round.
    """
    with _POOL_LOCK:
        pool_dir = paths.memory_pool_dir()
        if not pool_dir.exists():
            return
        for f in pool_dir.glob("*.jsonl"):
            try:
                if before_ts is None:
                    f.unlink()
                    continue
                kept: list[str] = []
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        kept.append(line)  # keep undecodable lines untouched
                        continue
                    if float(entry.get("timestamp") or 0) > before_ts:
                        kept.append(line)
                if kept:
                    f.write_text("\n".join(kept) + "\n", encoding="utf-8")
                else:
                    f.unlink()
            except OSError:
                continue


def pool_count() -> int:
    """Count pool entries (for UI display)."""
    return len(read_pool())
