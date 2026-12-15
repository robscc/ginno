"""Process-local ownership of live handles. Never restore authority from a PID or tab number."""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["shell", "browser_tab", "mcp_scope"]
Action = Literal["release", "retry"]


class ResourceKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind
    resource_id: str = Field(min_length=1, max_length=256)
    generation: str = Field(pattern="^[0-9a-f]{32}$")


class ResourceAction(ResourceKey):
    action: Action


class ResourceStatus(ResourceKey):
    session_id: str
    held_at: float
    released_at: float | None = None
    failed_at: float | None = None
    state: Literal["held", "releasing", "quarantined", "released", "protected"] = "held"
    reason: str = ""
    actions: list[Action] = Field(default_factory=lambda: ["release"])


class Conflict(Exception):
    pass


# Shell registration/finalization can run in worker threads. No awaits under this lock.
_lock = threading.RLock()
_entries: dict[str, Lease] = {}
_history: deque[str] = deque()
_FAILURE = {
    "shell": "尚未确认任务退出。请检查任务状态后重试停止。",
    "browser_tab": "未确认标签已关闭，已暂停操作该标签。请检查浏览器后重试。",
    "mcp_scope": "未确认会话专用连接已关闭，已暂停使用。请重试断开。",
}


class Lease:
    def __init__(self, owner: str, kind: Kind, key: str, close: Callable[[], Awaitable[None]],
                 valid: Callable[[], bool] | None = None):
        self.row = ResourceStatus(session_id=owner, kind=kind, resource_id=key,
                                  generation=uuid.uuid4().hex, held_at=time.time())
        self.close_handle: Callable[[], Awaitable[None]] | None = close
        self.valid = valid
        with _lock:
            _entries[self.row.generation] = self

    def snapshot(self) -> ResourceStatus:
        with _lock:
            if self.valid and self.row.state != "releasing" and not self.valid():
                if self.row.kind == "mcp_scope":
                    self.fail("会话专用连接已断开，请重试清理。下次使用时将重新连接。")
                else:
                    self.fail("原浏览器连接已断开，无法核实标签身份。请在原浏览器中手动检查并关闭。", retry=False)
            return self.row.model_copy(deep=True)

    def fail(self, reason: str = "", *, retry: bool = True) -> None:
        with _lock:
            if self.row.state in ("protected", "released"):
                return
            if self.row.state != "quarantined":
                self.row.failed_at = time.time()
            self.row.state = "quarantined"
            self.row.reason = reason or _FAILURE[self.row.kind]
            self.row.actions = ["retry"] if retry else []
            if not retry:
                self.valid = self.close_handle = None

    def finish(self, protected: str = "") -> None:
        with _lock:
            if self.row.released_at is not None:
                return
            self.row.state = "protected" if protected else "released"
            self.row.reason = protected
            self.row.actions = []
            self.row.released_at = time.time()
            self.valid = self.close_handle = None
            _history.append(self.row.generation)
            if len(_history) > 512:
                _entries.pop(_history.popleft(), None)

    async def release(self, action: Action, *, report_timeout: bool = False) -> ResourceStatus:
        with _lock:
            row = self.snapshot()
            if row.state in ("released", "releasing"):
                return row
            if action not in row.actions or self.close_handle is None:
                raise Conflict(row.reason or "状态已变化，请刷新后再操作。")
            self.row.state = "releasing"
            self.row.actions = []
            close = self.close_handle
        try:
            await close()
        except asyncio.CancelledError:
            self.fail()
            raise
        except TimeoutError:
            self.fail()
            if report_timeout:
                # Action callers need the cause, HTTP callers need the quarantined row.
                raise TimeoutError(self.row.reason) from None
        except Exception:
            self.fail()
        else:
            with _lock:
                if self.row.state == "releasing":
                    self.finish()
        return self.snapshot()


def resources(owner: str) -> list[ResourceStatus]:
    with _lock:
        return [item.snapshot() for item in _entries.values() if item.row.session_id == owner]


def resolve(owner: str, request: ResourceKey) -> Lease:
    with _lock:
        lease = _entries.get(request.generation)
        if not lease or (lease.row.session_id, lease.row.kind, lease.row.resource_id) != (
            owner, request.kind, request.resource_id
        ):
            raise Conflict("资源已过期或不属于此会话。请刷新列表。")
        return lease
