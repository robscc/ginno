"""Prompt injection for memory, driven by MemoryScope (技术方案 §6).

``build_injection`` returns the two texts ``world_state.memory`` renders
(private / global) plus the **actual** manifest: which entries rode the prompt
and why the rest did not. The manifest of the latest turn is kept per session
so ``GET /api/sessions/{sid}/memory-usage`` shows what really happened.
"""

from __future__ import annotations

from threading import Lock
from typing import Any

from .scope import MemoryScope
from .store import Selection, agent_store, select_entries, global_store

_LAST: dict[str, dict[str, Any]] = {}
_LOCK = Lock()
_MAX_TRACKED = 64


def _selection(scope: MemoryScope, budget: int) -> Selection:
    """Private text = the user's own index words + the selected entry bodies."""
    store = agent_store(scope.agent_id)
    index_text = store.user_index().strip()
    chosen, skipped, truncated = select_entries(store, budget)
    for entry in chosen:
        index_text += f"\n\n### [{entry.id}] {entry.summary}\n{entry.text}"
    index_text = index_text.strip()
    return Selection(index_text=index_text, entries=[e.to_dict() for e in chosen], skipped=skipped,
                     chars=len(index_text), truncated=truncated, budget=budget)


def build_injection(scope: MemoryScope, budget: int) -> tuple[str, str, dict[str, Any]]:
    """Return (private_text, global_text, manifest)."""
    private = ""
    skipped: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    truncated = False
    if scope.read_private:
        sel = _selection(scope, budget)
        private = sel.index_text
        entries, skipped, truncated = sel.entries, sel.skipped, sel.truncated
    else:
        skipped.append({"scope": "agent", "reason": "read_private_off" if scope.identity_ok else "identity_denied",
                        **({"detail": ",".join(scope.reasons)} if scope.reasons else {})})
    public = global_store().read_index().strip() if scope.read_global else ""
    if not scope.read_global:
        skipped.append({"scope": "global", "reason": "read_global_off"})
    manifest = {
        "mode": scope.mode,
        "agent_id": scope.agent_id if scope.identity_ok else "",
        "entries": entries,
        "skipped": skipped,
        "chars": len(private) + len(public),
        "truncated": truncated,
        "budget": budget,
    }
    return private, public, manifest


def record_manifest(session_id: str, manifest: dict[str, Any]) -> None:
    if not session_id:
        return
    with _LOCK:
        if len(_LAST) >= _MAX_TRACKED and session_id not in _LAST:
            _LAST.pop(next(iter(_LAST)))
        _LAST[session_id] = manifest


def last_manifest(session_id: str) -> dict[str, Any] | None:
    with _LOCK:
        m = _LAST.get(session_id)
        return dict(m) if m else None


def compute_manifest(scope: MemoryScope) -> dict[str, Any]:
    from ..world_state import DEFAULT_MEMORY_MAX_CHARS, context_settings

    budget = int(context_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
    _p, _g, manifest = build_injection(scope, budget)
    return manifest
