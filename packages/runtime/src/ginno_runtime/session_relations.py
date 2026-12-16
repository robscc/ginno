"""Exact-ID relation edits. Callers hold _IDX_LOCK through lookup and commit."""

from __future__ import annotations

from typing import Literal

from . import paths
from .server_shared import (
    _MANAGED_TURNS,
    _PENDING_RESUME,
    _RUNNING_TURNS,
    _SESSIONS,
    _TURN_TASKS,
    _log,
)
from .session_meta import _IDX_LOCK, _index_version, _session_meta_list, _write_index
from .session_sync.authority import authority_of, is_readonly_meta

Relation = Literal["watching", "watching_me", "assigned", "assigned_me", "orphan"]


def sync_readonly(meta: dict) -> bool:
    return is_readonly_meta(meta) or (authority_of(meta) or {}).get("writable") is False


def readonly(meta: dict) -> bool:
    return (
        sync_readonly(meta)
        or bool(meta.get("channel"))
        or str(meta.get("type", "")).startswith("channel")
    )


def active(sid: str) -> bool:
    task = _TURN_TASKS.get(sid)
    return any(
        sid in table for table in (_SESSIONS, _RUNNING_TURNS, _PENDING_RESUME, _MANAGED_TURNS)
    ) or (task is not None and not task.done())


class RelationError(Exception):
    def __init__(self, reason: str, status: int = 409):
        self.status = status
        self.reason = reason
        super().__init__(reason)


class IndexEdit:
    """One snapshot per project. Reject ambiguous IDs and unavailable indexes.

    Stage both ends before publishing. Same-project changes require one rename.
    Compensate completed renames on cross-project I/O failure.
    """

    def __init__(self, *, desktop: bool = True):
        self.desktop = desktop
        self.versions = {}
        self.projects: dict[str, list[dict]] = {}
        self.by_id: dict[str, tuple[str, dict]] = {}
        self.duplicates: set[str] = set()
        self.patches: dict[str, dict] = {}
        try:
            for project in (paths.home() / "projects").iterdir():
                if not project.is_dir():
                    continue
                try:
                    self.versions[project.name] = _index_version(
                        paths.session_index_path(project.name).stat()
                    )
                except FileNotFoundError:
                    continue
                rows = _session_meta_list(project.name, strict=True)
                self.projects[project.name] = rows
                for m in rows:
                    sid = m.get("id")
                    if not isinstance(sid, str) or not sid:
                        continue
                    if sid in self.by_id:
                        self.duplicates.add(sid)
                    self.by_id[sid] = project.name, m
        except (OSError, ValueError) as exc:
            raise RelationError("index_unavailable", 503) from exc

    def get(
        self, sid: str, *, optional: bool = False, inspect_channel: bool = False
    ) -> dict | None:
        if sid in self.duplicates:
            raise RelationError("ambiguous_id")
        if sid not in self.by_id:
            if optional:
                return None
            raise RelationError("session_not_found", 404)
        slug, m = self.by_id[sid]
        live = _SESSIONS.get(sid) or {}
        if live.get("project_slug") and live["project_slug"] != slug:
            raise RelationError("project_conflict")
        if sync_readonly(m) or sync_readonly(live):
            raise RelationError("readonly", 403)
        if self.desktop and not inspect_channel and (readonly(m) or readonly(live)):
            raise RelationError("channel_readonly", 403)
        return m

    def set(self, meta: dict, field: str, value: list) -> None:
        if value != (meta.get(field) or []):
            self.patches.setdefault(meta["id"], {})[field] = value

    def commit(self) -> None:
        from .worker_bus.watch import _WATCHED

        pending = dict.fromkeys(self.by_id[sid][0] for sid in self.patches)
        written = []
        try:
            for slug, version in self.versions.items():
                if _index_version(paths.session_index_path(slug).stat()) != version:
                    raise RelationError("index_changed")
            for slug in pending:
                rows = [{**m, **self.patches.get(m.get("id"), {})} for m in self.projects[slug]]
                _write_index(slug, rows)
                written.append(slug)
        except OSError as exc:
            for slug in reversed(written):
                try:
                    _write_index(slug, self.projects[slug])
                except OSError:
                    _log.exception("relation_rollback_failed project=%s", slug)
            raise RelationError("index_write_failed", 503) from exc
        for sid, patch in self.patches.items():
            if sid in _SESSIONS:
                _SESSIONS[sid].update(patch)
            if "subscribers" in patch:
                if patch["subscribers"]:
                    _WATCHED.add(sid)
                else:
                    _WATCHED.discard(sid)


def _without(meta: dict, field: str, peer: str, rel: str | None = None) -> list:
    key = "session_id" if field == "subscribers" else "id"
    return [
        e
        for e in meta.get(field) or []
        if not (isinstance(e, dict) and e.get(key) == peer and (rel is None or e.get("rel") == rel))
    ]


def _forget(edit: IndexEdit, meta: dict, peer: str) -> None:
    for field in ("linked_auto", "in_links", "subscribers"):
        edit.set(meta, field, _without(meta, field, peer))


def prune_deleted(deleted: set[str], *, replay: bool = False) -> None:
    """Only successful row deletions or explicit maintenance purge records count."""
    from .worker_bus.watch import _WATCHED, recall_subscription

    if not deleted:
        return
    try:
        with _IDX_LOCK:
            edit = IndexEdit()
            absent = deleted.difference(edit.by_id)
            if replay:
                absent = {sid for sid in absent if not active(sid)}
            if not absent:
                return
            pairs = set()
            for sid, (_, m) in edit.by_id.items():
                if sid in edit.duplicates or readonly(m) or readonly(_SESSIONS.get(sid) or {}):
                    continue
                for field in ("linked_auto", "in_links", "subscribers"):
                    key = "session_id" if field == "subscribers" else "id"
                    kept = []
                    for e in m.get(field) or []:
                        peer = e.get(key) if isinstance(e, dict) else None
                        if isinstance(peer, str) and peer in absent:
                            pairs.add((sid, peer))
                        else:
                            kept.append(e)
                    edit.set(m, field, kept)
            edit.commit()
            _WATCHED.difference_update(absent)
            for sid, peer in pairs:
                recall_subscription(sid, peer)
                recall_subscription(peer, sid)
    except (RelationError, OSError):
        _log.exception("relation_cleanup_incomplete count=%d", len(deleted))


def reconcile_deleted() -> None:
    from .maintenance import _read_state

    ids = _read_state().get("empty_sessions_purged_ids")
    if isinstance(ids, list):
        prune_deleted({sid for sid in ids if isinstance(sid, str) and sid}, replay=True)


async def unlink(
    me: str, peer: str, relation: Relation, *, stale_only: bool = False, desktop: bool = True
) -> dict:
    from .worker_bus.registry import project_status
    from .worker_bus.watch import _delivery_lock, recall_subscription

    if (
        not me
        or not peer
        or me == peer
        or (stale_only and relation != "watching")
        or relation not in ("watching", "watching_me", "assigned", "assigned_me", "orphan")
    ):
        raise RelationError("invalid_target", 400)
    source, target = (peer, me) if relation in ("assigned_me", "watching_me") else (me, peer)
    async with _delivery_lock(me if relation == "orphan" else target):
        with _IDX_LOCK:
            edit = IndexEdit(desktop=desktop)
            owner = edit.get(me)
            removed = 0
            if relation == "orphan":
                # Stale panel or a transiently missing live session: never edit a real pair.
                if peer in edit.by_id or active(peer):
                    raise RelationError("target_available")
                _forget(edit, owner, peer)
                removed = int(bool(edit.patches))
            else:
                # A writable session may stop its own outbound notifications even
                # when the subscriber is a channel. Leave the channel index untouched.
                a = edit.get(source, inspect_channel=relation == "watching_me")
                b = edit.get(target)
                if relation in ("watching", "watching_me"):
                    subs = _without(b, "subscribers", source)
                    removed = len(b.get("subscribers") or []) - len(subs)
                    # A subscription may have been renewed while the confirmation was open.
                    if stale_only and (removed or project_status(target, b) in ("missing", "unknown")):
                        raise RelationError("subscription_changed" if removed else "target_unverified")
                    edit.set(b, "subscribers", subs)
                    if not desktop or not (readonly(a) or readonly(_SESSIONS.get(source) or {})):
                        edit.set(a, "linked_auto", _without(a, "linked_auto", target, "watching"))
                else:
                    links = _without(a, "linked_auto", target, "assigned")
                    # assigned used to mask the cross-project watch stamp.
                    watch = next(
                        (
                            s
                            for s in b.get("subscribers") or []
                            if isinstance(s, dict) and s.get("session_id") == source
                        ),
                        None,
                    )
                    if (
                        watch
                        and links != a.get("linked_auto", [])
                        and not any(isinstance(e, dict) and e.get("id") == target for e in links)
                    ):
                        links.append({"id": target, "rel": "watching", "ts": watch.get("since", 0)})
                    edit.set(a, "linked_auto", links)
                    edit.set(b, "in_links", _without(b, "in_links", source, "assigned-by"))
                    removed = int(bool(edit.patches))
            edit.commit()
            if stale_only:
                removed = int(bool(edit.patches))
            elif relation in ("watching", "watching_me", "orphan"):
                recall_subscription(source, target)
            if relation == "orphan":
                recall_subscription(peer, me)
            return {"ok": True, "target": peer, "relation": relation, "removed": removed}
