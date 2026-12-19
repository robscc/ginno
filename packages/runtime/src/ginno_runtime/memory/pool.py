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


def _pool_dir(agent_id: str | None = None) -> Path:
    """Global pool (legacy layout) or one agent's private pool (``agents/<id>/.memory/pool``,
    outside the scanned ``memory/`` content dir)."""
    from .store import agent_store, valid_agent_id

    d = agent_store(agent_id).pool_dir if agent_id and valid_agent_id(agent_id) else paths.memory_pool_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def append_to_pool(
    session_id: str, agent_id: str | None, text: str, cited: bool = False, *, tags: list[str] | None = None,
    target: str | None = None,
    user_message_id: str | None = None, user_text: str | None = None, capture_proof: dict[str, Any] | None = None,
) -> bool:
    """Append a sanitized assistant turn to the pool.

    ``cited`` marks turns whose citations were verified against registered
    sources — a quality signal the distiller weights when extracting knowledge
    (evidence over hearsay).

    ``target="agent"`` routes the entry into the bound agent's **private** pool
    (``agents/<id>/.memory/pool``) so it can never distill into the global
    MEMORY.md. ``target=None`` keeps the legacy global pool for callers that
    predate scoping (and for legacy tests); runtime paths always pass a scope.

    P1 provenance (only written when the caller can vouch for it, i.e. the
    finalize stage that owns the turn):

    * ``user_message_id`` — the id of the user row this reply answers
      (``== HumanMessage.id ==`` the history projection's row id). Automatic
      distillation pairs a sample with its user message **only** by this id,
      never by time window or text similarity.
    * ``user_text`` — sanitized user text of that row, so pairing needs no
      checkpoint read.
    * ``capture_proof`` — ``{"policy": <memory_policy.capture>, "global": bool}``
      captured when the sample was written: proof that passive capture was
      allowed **at that moment**. Samples without it are never auto-paired.
    """
    sanitized = sanitize_for_memory(text)
    if not sanitized:
        return False
    private = target == "agent" and bool(agent_id)
    with _POOL_LOCK:
        entry = {
            "session_id": session_id,
            "agent_id": agent_id,
            "timestamp": time.time(),
            "content": sanitized,
            "cited": cited,
            "id": secrets.token_hex(8),
            "scope": "agent" if private else "global",
        }
        if tags:
            entry["tags"] = tags
        # 可信来源证据（契约 §9.5）：只由采集入口写入；读路径不猜测、不回填
        if user_message_id:
            entry["user_message_id"] = str(user_message_id)
            entry["user_text"] = sanitize_for_memory(user_text or "")
            entry["capture_proof"] = dict(capture_proof) if capture_proof else {}
        pool_file = _pool_dir(agent_id if private else None) / f"{time.time_ns()}-{secrets.token_hex(8)}.jsonl"
        write_text(pool_file, json.dumps(entry, ensure_ascii=False) + "\n", replace=False)
        return True


def pool_is_mixed(entries: list[dict[str, Any]]) -> bool:
    """Legacy global pool holding turns that belonged to an agent (mixed origin).

    Such drafts are frozen for auto-apply and flagged for source review
    (技术方案 §6「全局旧池存在混合来源时冻结自动应用」).
    """
    return any(e.get("agent_id") for e in entries)


def read_pool(agent_id: str | None = None) -> list[dict[str, Any]]:
    """Read pool entries (sorted by timestamp) — the global pool, or one agent's private pool."""
    from .store import valid_agent_id

    entries: list[dict[str, Any]] = []
    with _POOL_LOCK:
        pool_dir = _pool_dir(agent_id) if agent_id and valid_agent_id(agent_id) else paths.memory_pool_dir()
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


def clear_pool(
    before_ts: float | None = None, *, agent_id: str | None = None, entry_ids: set[str] | None = None,
) -> None:
    """Delete pool files after summarization.

    With ``before_ts`` (the draft's pool cutoff), only entries captured at or
    before that timestamp are removed — turns that arrived while the draft was
    pending review survive and distill next round. With ``entry_ids`` only the
    exact confirmed sample ids are removed (newer same-second turns survive).
    """
    from .store import valid_agent_id

    with _POOL_LOCK:
        pool_dir = _pool_dir(agent_id) if agent_id and valid_agent_id(agent_id) else paths.memory_pool_dir()
        if not pool_dir.exists():
            return
        for f in pool_dir.glob("*.jsonl"):
            try:
                if before_ts is None and entry_ids is None:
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
                    if entry_ids is not None:
                        if entry.get("id") not in entry_ids:
                            kept.append(line)
                        continue
                    if float(entry.get("timestamp") or 0) > before_ts:
                        kept.append(line)
                if kept:
                    f.write_text("\n".join(kept) + "\n", encoding="utf-8")
                else:
                    f.unlink()
            except OSError:
                continue


def pool_count(agent_id: str | None = None) -> int:
    """Count pool entries (for UI display)."""
    return len(read_pool(agent_id))
