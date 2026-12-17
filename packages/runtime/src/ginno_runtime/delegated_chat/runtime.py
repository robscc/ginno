"""Assembly and owner policy for the desktop runtime's delegated chat service."""

import asyncio
import os

from .. import paths
from ..origin_guard import DEFAULT_ALLOWED_ORIGINS, LOOPBACK_ORIGIN_RE
from ..session_meta import _session_meta_list

_service = None
_connectors = None
_start_lock = asyncio.Lock()


def desktop_origin(origin: str | None) -> bool:
    return origin is None or origin in DEFAULT_ALLOWED_ORIGINS or bool(LOOPBACK_ORIGIN_RE.fullmatch(origin))


def owner_meta(project_slug: str, session_id: str) -> dict | None:
    for value in (project_slug, session_id):
        if not value or value in (".", "..") or "/" in value or "\\" in value or "\0" in value:
            return None
    return next((meta for meta in _session_meta_list(project_slug) if meta.get("id") == session_id), None)


def project_accessible(project_slug: str) -> bool:
    """The project-level half of `owner_meta`: a well-formed slug whose data directory exists."""
    if not project_slug or project_slug in (".", "..") or any(ch in project_slug for ch in "/\\\0"):
        return False
    try:
        return paths.project_sessions_dir(project_slug).is_dir()
    except (OSError, ValueError):
        return False


def owner_identity(project_slug: str, session_id: str) -> tuple | None:
    meta = owner_meta(project_slug, session_id)
    if (meta is None or meta.get("type") not in (None, "main") or any(meta.get(key) for key in (
        "channel", "remote_peer", "parent_session_id", "subagent", "workflow_id", "archived", "exec_mount",
    ))):
        return None
    return (meta.get("created"), meta.get("delegated_chat_generation"))


async def _validate_resources(project_slug, session_id, selected):
    from .coordinator import DelegatedChatError
    from .turn_files import _authorized_path, _path, _workspace

    context = {"project_slug": project_slug, "session_id": session_id, "resources": selected}

    def validate():
        try:
            _, base, _ = _workspace(context)
            paths = [_authorized_path(context, value) for value in selected]
            if any(not path.is_file() or path != _path(base, value) for path, value in zip(paths, selected)):
                raise PermissionError
            return [str(path) for path in paths]
        except (OSError, ValueError, RuntimeError) as error:
            raise DelegatedChatError("Resource must be a selected file in the owner workspace") from error

    return await asyncio.to_thread(validate)


async def _notify(payload):
    from ..server_shared import _push_session_event

    if owner_identity(payload["project_slug"], payload["session_id"]) is not None:
        await _push_session_event(payload["session_id"], payload["type"], payload)


def service():
    return _service


def _pool():
    return _service.shim if _service is not None else None


def connectors():
    global _connectors
    if _connectors is None:
        from .connectors import ConnectorManager

        _connectors = ConnectorManager(paths.home() / "delegated-connectors", _pool, _ensure_pool)
    return _connectors


async def _ensure_pool():
    await start(force=True)
    return _pool()


async def start(*, force=False):
    async with _start_lock:
        if _service is None:
            await _start(force)


async def _start(force):
    global _service
    from .connector_git import ConnectorError
    from .coordinator import DEFAULT_FINISH_GRACE_SECONDS, DelegatedChatService
    from .shim import ShimPool, _load_instances

    home = paths.home()
    config = home / "delegated-chat-shims.json"
    database = home / "delegated-chat.sqlite3"
    try:
        managed = connectors().instances()
    except (ConnectorError, OSError):
        managed = ()
    if not (force or managed or database.exists() or _load_instances(config)):
        return

    from ..server_shared import running_turn_alive
    from .feedback import Feedback
    from .turns import LocalTurnDriver

    pool = ShimPool(config, lambda *args: instance.on_shim_event(*args),
                    lambda *args: instance.on_shim_disconnect(*args),
                    on_reconnect=lambda *args: instance.on_shim_reconnect(*args), managed=managed)
    try:
        grace = int(os.environ.get("GINNO_DELEGATED_FINISH_GRACE_SECONDS", ""))
    except ValueError:
        grace = DEFAULT_FINISH_GRACE_SECONDS
    instance = DelegatedChatService(database, pool, LocalTurnDriver(), on_owner_event=_notify,
                                    validate_resources=_validate_resources, owner_identity=owner_identity,
                                    finish_grace_seconds=grace if 1 <= grace <= 3600 else DEFAULT_FINISH_GRACE_SECONDS,
                                    feedback_factory=lambda owner: Feedback(owner, owner_busy=running_turn_alive))
    try:
        await instance.start()
    except BaseException:
        await instance.close()
        raise
    _service = instance


async def stop():
    global _service, _connectors
    manager, _connectors = _connectors, None
    if manager is not None:
        await manager.close()
    async with _start_lock:
        instance, _service = _service, None
        if instance is not None:
            await instance.close()


def observe_task(record, kind):
    if _service is None or kind not in {"finished", "stopped", "timeout", "interrupted", "failed_to_start"}:
        return
    sid = record.get("origin_session")
    if not sid:
        return
    from ..session_meta import _find_meta
    from .feedback_actions import task_view

    owner = _find_meta(sid)
    if owner:
        _service.observe_operation(owner[1], sid, f"task:{record['id']}:{kind}", task_view(record))


def observe_plan_item(slug, sid, plan, item_id):
    if _service is None:
        return
    item = next(row for row in plan["items"] if row["item_id"] == item_id)
    value = {key: item.get(key) for key in ("item_id", "goal", "status", "result_summary", "error")}
    _service.observe_operation(slug, sid, f"plan:{plan['plan_id']}:{item_id}:{item.get('settled_at')}", value)


def retire_owner(project_slug: str, session_id: str, reason: str):
    from uuid import uuid4

    from ..session_meta import _session_meta_patch

    instance = service()
    if reason != "deleted" and (instance is not None or (paths.home() / "delegated-chat.sqlite3").exists()):
        _session_meta_patch(project_slug, session_id, {"delegated_chat_generation": uuid4().hex}, touch=False)
    if instance is not None:
        instance.retire_owner(project_slug, session_id, reason)
