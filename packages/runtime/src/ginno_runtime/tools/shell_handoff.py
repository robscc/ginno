"""Move a supervised foreground build to the task center without rerunning it."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage

from ..tasks import get_registry, store
from ..tasks.registry import _WATCHDOG_PREFIX, _sidecar_pid_env

_LOG = logging.getLogger(__name__)
# Exact, workspace-specific opt-in plus a small set of build/test entry points.
# Each command must be a single invocation, with no shell syntax or redirect.
_SIMPLE = re.compile(r"[A-Za-z0-9_.:+/ -]+\Z")
_ALLOWED = (("pytest",), ("python", "-m", "pytest"), ("uv", "run", "pytest"),
            ("cargo", "check"), ("cargo", "test"), ("pnpm", "build"), ("pnpm", "test"),
            ("pnpm", "-C"), ("make", "test"), ("make", "build"))
_DENIED = frozenset({"publish", "deploy", "release", "install", "push", "upload", "delete", "clean", "exec", "dlx"})
_TAIL_LIMIT = 80_000


def admissible(cwd: str | None, command: str) -> bool:
    """Structure check only: a known build/test entry point in a real directory.

    Registration in settings is the separate approval step, see ``allowed``."""
    if not cwd or not _SIMPLE.fullmatch(command):
        return False
    args = tuple(command.split())
    if not args or _DENIED.intersection(arg.casefold() for arg in args):
        return False
    if args[:2] == ("pnpm", "-C") and (len(args) != 4 or args[3] not in {"build", "test", "typecheck"}):
        return False
    return any(args[:len(prefix)] == prefix for prefix in _ALLOWED)


def allowed(cwd: str | None, command: str) -> bool:
    if not admissible(cwd, command):
        return False
    approved = store.config()["shell_handoff_commands"].get(str(Path(cwd).resolve()))
    return isinstance(approved, list) and command in approved


class Handoff:
    def __init__(self, sid: str, turn: str, call: str, command: str) -> None:
        self.sid, self.turn, self.call = sid, turn, call
        self.command = command
        self.pid: int | None = None
        self.cwd: str | None = None
        self.started_at = time.time()
        self.exit_code: int | None = None
        self.timed_out = False
        self.cancelled = False
        self.uncertain = True
        self.finished = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.task_id: str | None = None
        self.receipt: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.worker: asyncio.Task
        self.output: deque[str] = deque()
        self.size = 0
        self.log_cap = max(1, store.config()["log_cap_mb"]) * 1024 * 1024
        self.log_size = 0
        self.log_failed = False

    def launch_args(self, argv: list[str], env: dict | None):
        return [*argv[:-1], _WATCHDOG_PREFIX + argv[-1]], {**(os.environ if env is None else env), **_sidecar_pid_env()}

    def started(self, pid: int, cwd: str) -> None:
        with self.lock:
            self.pid, self.cwd = pid, cwd

    def capture(self, text: str) -> None:
        if not text:
            return
        with self.lock:
            if self.task_id:
                self._append(self.task_id, text)
                return
            self.output.append(text)
            self.size += len(text)
            while self.size > _TAIL_LIMIT:
                self.size -= len(self.output.popleft())

    def _append(self, task_id: str, text: str) -> None:
        data = text.encode("utf-8", "replace")[:max(0, self.log_cap - self.log_size)]
        if not data or self.log_failed:
            return
        try:
            store.append_log(task_id, data)
            self.log_size += len(data)
        except OSError:
            self.log_failed = True
            _LOG.warning("shell_handoff_log_write_failed task=%s", task_id)

    def eligible(self) -> bool:
        return bool(self.pid and not self.finished.is_set() and not self.stop.is_set()
                    and not self.worker.done() and allowed(self.cwd, self.command))

    def transfer(self) -> str:
        with self.lock:
            if self.task_id:
                return self.task_id
            if not self.eligible():
                raise ValueError("The command is no longer eligible for background execution")
            task_id = f"t_{uuid.uuid4().hex[:8]}"
            record = {
                "id": task_id, "source": "shell_handoff", "title": self.command, "command": self.command,
                "cwd": self.cwd, "pid": self.pid, "origin_session": self.sid, "origin_turn": self.turn,
                "tool_use_id": self.call, "notify": True, "status": store.STATUS_RUNNING,
                "mode": "run", "started_at": self.started_at, "created_at": self.started_at,
                "ended_at": None, "exit_code": None, "timeout_s": None, "detached": False,
            }
            get_registry().adopt_shell(record, self.stop, self.worker)
            self.task_id = task_id
            self._append(task_id, "".join(self.output))
            self.output.clear()
            self.receipt.set_result(task_id)
            return task_id

    def complete(self, result) -> None:
        with self.lock:
            if result is not None:
                self.exit_code = result.exit_code
                self.timed_out = result.timed_out
                self.cancelled = result.cancelled
                self.uncertain = result.uncertain
            self.finished.set()

    def settle(self, worker: asyncio.Task) -> None:
        _active.pop((self.sid, self.call), None)
        error = None if worker.cancelled() else worker.exception()
        if self.task_id:
            status = (store.STATUS_INTERRUPTED if self.uncertain or error or worker.cancelled()
                      else store.STATUS_STOPPED if self.cancelled
                      else store.STATUS_TIMEOUT if self.timed_out else store.STATUS_FINISHED)
            try:
                get_registry().finish_shell_handoff(self.task_id, status, self.exit_code)
            except Exception:
                _LOG.exception("shell_handoff_finalize_failed task=%s", self.task_id)


current: ContextVar[Handoff | None] = ContextVar("shell_handoff", default=None)
_active: dict[tuple[str, str], Handoff] = {}


def lookup(sid: str, call: str) -> Handoff | None:
    return _active.get((sid, call))


def saved_receipt(sid: str, turn: str, call: str) -> ToolMessage | None:
    if not (sid and turn and call):
        return None
    for record in store.read_index().values():
        if (record.get("source"), record.get("origin_session"), record.get("origin_turn"), record.get("tool_use_id")) == (
                "shell_handoff", sid, turn, call):
            return _receipt(call, record["id"], record["status"])
    return None


def _receipt(call: str, task_id: str, status: str = store.STATUS_RUNNING) -> ToolMessage:
    return ToolMessage(tool_call_id=call, name="bash", content=(
        f"Command moved to background task {task_id}; last known status: {status}. "
        "Use task notifications or logs for the final result. Do not rerun the command."),
        additional_kwargs={"ginno_background_task": task_id})


def _skill_allows(state: dict) -> bool:
    from ..skills.loader import SkillLoader, SkillScope, session_access_roots

    from ..skills.policy import sticky_skill_allowed

    names = set(state.get("active_skills") or ()) | set(state.get("sticky_skills") or ())
    if not names:
        return True
    # 重验共用一份索引/决策（PERF-01）；background 读取仍走旧的无策略加载器。
    scope = SkillScope.from_state(state) if state.get("agent_id") else None
    checker = SkillLoader(project_slug=state.get("project_slug"), extra_dirs=tuple(state.get("skill_dirs") or ()),
                          access_roots=session_access_roots(state), scope=scope) if scope is not None else None
    policy = checker.policy() if checker is not None else None
    # 已被角色/会话策略关闭的技能不再约束 shell handoff（它已不生效）。
    names = {n for n in names if sticky_skill_allowed(n, state, loader=checker, policy=policy)}
    if not names:
        return True
    loader = SkillLoader(project_slug=state.get("project_slug"), extra_dirs=tuple(state.get("skill_dirs") or ()),
                         access_roots=session_access_roots(state))
    return all((skill := loader.get(name)) is not None and skill.background for name in names)


async def wrap_tool_call(request: Any, execute):
    from .native_result import native_supported

    cfg = request.runtime.config.get("configurable", {})
    call = request.tool_call
    turn = cfg.get("_ui_turn_id") or cfg.get("turn_id")
    command = (call.get("args") or {}).get("command")
    if (not cfg.get("shell_handoff_enabled") or call.get("name") != "bash"
            or not native_supported(request.tool) or not (cfg.get("thread_id") and turn and call.get("id"))
            or not isinstance(command, str)):
        return await execute(request)
    if receipt := saved_receipt(cfg["thread_id"], turn, call["id"]):
        return receipt
    if not _skill_allows(request.state):
        return await execute(request)
    handoff = Handoff(cfg["thread_id"], turn, call["id"], command)
    key = handoff.sid, handoff.call
    if key in _active:
        return await execute(request)
    token = current.set(handoff)
    try:
        worker = handoff.worker = asyncio.create_task(execute(request))
    finally:
        current.reset(token)
    _active[key] = handoff
    worker.add_done_callback(handoff.settle)
    try:
        await asyncio.wait({worker, handoff.receipt}, return_when=asyncio.FIRST_COMPLETED)
        if handoff.receipt.done():
            return _receipt(handoff.call, handoff.receipt.result())
        return worker.result()
    finally:
        if not handoff.receipt.done():
            handoff.stop.set()
            handoff.receipt.cancel()
