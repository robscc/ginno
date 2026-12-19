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
from .store import MemoryEntry, MemoryStore, Selection, agent_store, select_entries, global_store

_LAST: dict[str, dict[str, Any]] = {}
_LOCK = Lock()
_MAX_TRACKED = 64


def ineffective_states(store: MemoryStore) -> dict[str, str]:
    """``{entry_id: skipped_reason}`` for entries whose P1 sidecar state is not ``effective``.

    Loaded in **one** read of ``p1/entries.json`` (no per-entry reads, no checkpoint access).
    Entries without a sidecar record count as effective, same as ``p1_core.fact_of``."""
    if not getattr(store, "agent_id", None):
        return {}
    try:
        from .p1_core import _load_entries
    except ImportError:  # p1 sidecar not present: nothing is archived
        return {}
    out: dict[str, str] = {}
    for eid, rec in _load_entries(store).items():
        state = str((rec or {}).get("state") or "effective")
        if state != "effective":
            out[eid] = "archived" if state == "archived" else "superseded"
    return out


def granted_entries(scope: MemoryScope, store: MemoryStore | None = None) -> list:
    """The bound agent's live (non-legacy, non-deleted, **effective**) entries that
    this team session was explicitly granted. Empty for personal scopes."""
    from .store import agent_store

    want = _current_grant(scope)
    if not scope.is_team or not want:
        return []
    store = store or agent_store(scope.agent_id)
    dead = ineffective_states(store)
    # 逐个校验版本：只放行 id 与 revision 都与授权一致的有效条目。
    return [e for e in _matching(store, want) if e.id not in dead and not e.legacy]


def _current_grant(scope: MemoryScope) -> tuple[tuple[str, int], ...]:
    """该 scope 所持、且仍在名册**现行**授权里的 (条目, 版本)。

    scope 是某一时刻的快照；撤销 / 重新授权只改名册。这里重新查名册：已撤销的
    条目不再生效；重新授权到新版本的条目也不会被持旧版本的旧 scope 放行。"""
    from ..session_meta import _resolve_session_meta
    from .scope import _resolve_team, grant_map

    held = scope.granted_entries
    if not held or not scope.session_id or not scope.team_id:
        return ()
    try:
        session = _resolve_session_meta(scope.session_id)
        session = dict(session) if isinstance(session, dict) else {}
        team, member, role, deny = _resolve_team(session, scope.session_id)
    except Exception:  # noqa: BLE001 — 名册 / 会话登记读不出 → 不放行
        return ()
    if deny or str((team or {}).get("id") or "") != scope.team_id or role != scope.team_role:
        return ()
    # 与 resolve_scope 同一取法：成员实例取成员记录，主会话 / 子树取团队记录
    live = grant_map(member if member is not None else team)
    return tuple((eid, rev) for eid, rev in held if live.get(eid) == rev)


def _matching(store: MemoryStore, want: tuple[tuple[str, int], ...]) -> list[MemoryEntry]:
    by_id = {eid: rev for eid, rev in want}
    return [e for e in store.entries() if e.id in by_id and e.revision == by_id[e.id]]


def _grant_skipped(scope: MemoryScope) -> list[dict[str, str]]:
    """Manifest rows for granted ids that did not reach the prompt."""
    store = agent_store(scope.agent_id)
    dead = ineffective_states(store)
    out: list[dict[str, str]] = []
    for eid, rev in scope.granted_entries:
        entry = store.get(eid)
        if entry is None:
            out.append({"entry_id": eid, "reason": "deleted"})
        elif entry.revision != rev:
            out.append({"entry_id": eid, "reason": "entry_updated"})
        elif eid in dead:
            out.append({"entry_id": eid, "reason": dead[eid]})
    return out


def _selection(scope: MemoryScope, budget: int) -> Selection:
    """Private text = the user's own index words + the selected entry bodies.

    A team session never gets the index words: only the bodies of the entries
    granted to it in this team, in the same pinned → updated order."""
    store = agent_store(scope.agent_id)
    # 只让有效条目生效：archived / superseded 等在预算与授权**之前**排除（状态一次批量加载），
    # 它们不占预算、不出现在提示词里，只以 skipped 行解释原因。
    dead = ineffective_states(store)
    if not scope.is_team:
        index_text = store.user_index().strip()
        chosen, skipped, truncated = select_entries(store, budget, exclude=dead)
    else:
        index_text, skipped = "", []
        # 单次读取：这里校验过的对象就是进提示词的对象，校验后不再按 id 二次读取
        chosen = granted_entries(scope, store)
        # 被授权但已删除 / 已更新（旧授权失效）/ 已归档 / 被取代的条目同样只报原因，不进提示词
        skipped.extend(_grant_skipped(scope))
        if not chosen:
            skipped.append({"scope": "agent", "reason": "no_granted_entries"})
        truncated = False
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
        if scope.is_team:
            # 团队：未读私有要么是总开关关闭，要么是本群没有授权条目——都不暴露是哪条。
            reason = "team_private_off" if not scope.policy["team_private"] else "no_private_grant"
        else:
            reason = "read_private_off" if scope.identity_ok else "identity_denied"
        skipped.append({"scope": "agent", "reason": reason,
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
