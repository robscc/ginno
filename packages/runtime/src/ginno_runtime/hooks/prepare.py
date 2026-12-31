"""One cancellable Prepare per physical attempt. No tool arguments cross the hook boundary."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from ..code_mode.contract import fingerprint, path_identity
from .dispatcher import HookDispatcher, HookEvent

LIMIT = 2.0
log = logging.getLogger("ginno.prepare")


class Veto(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(
            f"[error] {code} 未派发。请检查 Prepare 钩子、权限和目标，重新观测后确认，禁止自动重放。"
        )


def version(path):
    try:
        s = path.stat()
        return s.st_dev, s.st_ino, s.st_ctime_ns
    except FileNotFoundError:
        return None


def authority(sid, hooks):
    from .. import context_folders, server_shared, session_meta

    inbound_policy = getattr(hooks, "policy", None)
    hooks = getattr(hooks, "underlying", hooks)
    live = server_shared._SESSIONS.get(sid)
    found = session_meta._find_meta(sid) if sid else None
    meta, slug = found or ({}, None)
    # A2A creates a fresh worker process on resume. Bind the checkpoint to
    # its policy and persisted session instead of a process-local object id.
    identity = id(live)
    if meta.get("type") == "a2a" and inbound_policy is not None:
        from ..a2a.inbound_exec import ExecPolicy

        if isinstance(inbound_policy, ExecPolicy):
            identity = ("a2a", inbound_policy.to_dict(), live is not None)
    keys = (
        "workspace",
        "primary_path",
        "context_dirs",
        "context_folders",
        "primary_folder",
        "exec_mount",
        "readonly",
        "read_only",
        "archived",
        "parent_session_id",
        "agent_id",
        "type",
    )
    return fingerprint(
        (
            sid,
            slug,
            identity,
            [{k: row.get(k) for k in keys} for row in (meta, live or {})],
            version(paths.settings_path()),
            version(context_folders.folders_path()),
            getattr(hooks, "settings", None),
            getattr(hooks, "_plugin_hooks", None),
        )
    )


@dataclass
class Attempt:
    sid: str
    hooks: object
    plugins: bool
    task: asyncio.Task
    stamp: str
    expected: str | None = None
    used: bool = False

    def check(self):
        if self.task.done() or self.task.cancelling():
            raise Veto("PREPARE_CANCELLED")
        if self.stamp != authority(self.sid, self.hooks):
            raise Veto("PREPARE_STALE")


_current: ContextVar[Attempt | None] = ContextVar("physical_attempt", default=None)


@contextmanager
def bind(sid, hooks, plugins=True, stamp=None, expected=None):
    attempt = Attempt(
        sid, hooks, plugins, asyncio.current_task(), stamp or authority(sid, hooks), expected
    )
    token = _current.set(attempt)
    try:
        yield attempt
    finally:
        _current.reset(token)


def current():
    return _current.get()


def configured(attempt, name):
    if not attempt or not attempt.hooks:
        return False
    hooks = getattr(attempt.hooks, "underlying", attempt.hooks)
    return not isinstance(hooks, HookDispatcher) or bool(
        hooks._hooks_for("Prepare", name, include_plugin=attempt.plugins)
    )


async def run(name, backend):
    attempt = current()
    if not attempt:
        return False
    attempt.check()
    if attempt.used:
        raise Veto("PREPARE_REPLAY")
    attempt.used = True
    op = None
    try:
        if not configured(attempt, name):
            return False
        op = secrets.token_hex(12)
        event = HookEvent("Prepare", {"tool": name, "backend": backend, "operation_id": op})
        log.info("prepare operation=%s tool=%s backend=%s", op, name, backend)
        job = asyncio.create_task(
            attempt.hooks.dispatch(event, matcher=name, plugin_hooks=attempt.plugins)
        )

        def stop_listener(_):
            job.cancel()

        attempt.task.add_done_callback(stop_listener)
        try:
            done, _ = await asyncio.wait({job}, timeout=LIMIT)
            if not done:
                raise Veto("PREPARE_TIMEOUT")
            if job.cancelled():
                raise Veto("PREPARE_CANCELLED")
            if any(r.block for r in job.result()):
                raise Veto("PREPARE_DENIED")
        finally:
            attempt.task.remove_done_callback(stop_listener)
            if not job.done():
                job.cancel()
                job.add_done_callback(lambda j: None if j.cancelled() else j.exception())
        attempt.check()
        log.info("prepare_allowed operation=%s", op)
        return True
    except Veto as exc:
        log.info("prepare_blocked operation=%s code=%s", op, exc.code)
        raise
    except asyncio.CancelledError:
        log.info("prepare_blocked operation=%s code=PREPARE_CANCELLED", op)
        raise
    except Exception:
        log.info("prepare_blocked operation=%s code=PREPARE_ERROR", op)
        raise Veto("PREPARE_ERROR") from None


def local(name, base: Path, requested=".", *, target=None, guard=None, extra=None):
    """Called in the file/shell worker after validation, including Code Mode."""
    attempt = current()
    if not attempt:
        return lambda: None
    raw = base / requested

    def snapshot():
        path = raw.resolve()
        if target is not None and path != target:
            raise Veto("PREPARE_STALE")
        if guard:
            guard(path, write=True)
        return (
            path_identity(base),
            path_identity(path.parent),
            path_identity(path),
            version(path) if target is not None else None,
            extra() if extra else None,
        )

    try:
        attempt.check()
        before = snapshot()
        if attempt.expected and attempt.expected != local_target(base, requested, name):
            raise Veto("PREPARE_STALE")
        if configured(attempt, name):
            job = asyncio.run_coroutine_threadsafe(run(name, "local"), attempt.task.get_loop())
            try:
                job.result(LIMIT)
            except concurrent.futures.TimeoutError:
                job.cancel()
                raise Veto("PREPARE_TIMEOUT") from None
            except concurrent.futures.CancelledError:
                raise Veto("PREPARE_CANCELLED") from None
    except Veto:
        raise
    except Exception:
        raise Veto("PREPARE_ERROR") from None

    def check():
        try:
            attempt.check()
            if snapshot() != before:
                raise Veto("PREPARE_STALE")
        except Exception:
            raise Veto("PREPARE_STALE") from None

    check()
    return check


def covered(name, args):
    from ..tools.browser_tools import BROWSER_TOOL_NAMES, browser_mutates

    return name in ("write_file", "edit_file", "bash", "ginno_computer_use", "dsh_computer_use") or (
        name in BROWSER_TOOL_NAMES and name != "browser_stop" and browser_mutates(name, args)
    )


def local_target(base, requested, name):
    path = base / requested
    return fingerprint(
        (
            path_identity(base),
            path_identity(path),
            path_identity(path.resolve().parent),
            version(path) if name != "bash" else None,
        )
    )


def browser_target(frame, *, original_sockets=None):
    from ..browser.activity import tracks
    from ..cua_access import local_ui
    from ..server_shared import _SESSION_WS

    track = tracks[frame.backend]
    state = track.tabs.get(frame.tab_id)
    # Additional session subscribers may connect while a CUA request is parked.
    # Only the exact original UI peers can satisfy the pre-dispatch binding.
    peers = _SESSION_WS.get(frame.grant.root, ())
    if original_sockets is not None:
        peers = [old for old in original_sockets if any(ws is old for ws in peers)]
    return fingerprint(
        (
            frame.grant,
            frame.route_revision,
            frame.control,
            tuple(id(ws) for ws in peers if local_ui(ws)),
            frame.tab_id, frame.current, frame.target,
            frame.document,
            id(frame.connection),
            frame.files,
            track.generation,
            state.revision if state else 0,
        )
    )


# Only the digest travels through a parked checkpoint. Keep the display labels
# bounded and local, without page paths, arguments or live handles.
_browser_labels: dict[str, tuple[str, ...]] = {}


def browser_labels(digest: str) -> tuple[str, ...]:
    return _browser_labels.get(digest, ())


def needs_scope(name, args, decision):
    from ..tools.browser_tools import BROWSER_TOOL_NAMES

    return covered(name, args) or (
        decision == "ask" and name in BROWSER_TOOL_NAMES and name != "browser_stop"
    )


async def admission(sid, name, args, cwd):
    """Only a target digest may be checkpointed across an interactive approval."""
    if name in ("ginno_computer_use", "dsh_computer_use"):
        from ..desktop_cua import revision

        if not (generation := revision(sid)):
            raise Veto("PREPARE_STALE")
        return generation
    if name.startswith("browser_"):
        from ..browser.access import prepare_browser
        from ..browser.routing import selected

        backend = selected(sid)
        frame = await prepare_browser(sid, name, args, backend)
        return label_browser(frame)
    return local_target(Path(cwd), args.get("path", "."), name)


def label_browser(frame):
    digest = browser_target(frame)
    if len(_browser_labels) >= 128:
        _browser_labels.pop(next(iter(_browser_labels)))
    _browser_labels[digest] = frame.grant.resources
    return digest
