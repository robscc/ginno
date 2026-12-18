"""One local window, one explicit command, one expiring connection per root chat."""

from __future__ import annotations

import asyncio
import logging
import secrets
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict

from . import cua_access, paths, server_shared
from .cua_native import Denied, NativeClient, _exclusive_input
from .hooks import prepare
from .tools.action_evidence import REJECTED, UNKNOWN, UNVERIFIED, VERIFIED
from .tools.external_agents import dsh_cua as dsh

log = logging.getLogger("ginno.turn.cua")
NAMES = {"native": "ginno_computer_use", "dsh": "dsh_computer_use"}
HINTS = {
    "NOT_INSTALLED": "当前包缺少 GinnoAX，请核对安装包。",
    "UNTRUSTED_PATH": "仅支持正式包内固定 runtime 路径，开发热切换不可用。",
    "SIGNATURE_UNSUPPORTED": "宿主与 helper 需同一叶证书，临时签名包不支持。",
    "INVALID_SIGNATURE": "签名无效，请核对安装包。",
    "STALE_APP": "请选择正在运行且未隐藏的系统 TextEdit 进程。",
    "AX_DENIED": "原生辅助功能预检未通过。",
    "AX_READ": "无法读取或核验文本编辑窗口的辅助功能结构。请核对目标窗口及其对话框。",
    "TREE_LIMIT": "窗口控件数量或层级超出读取范围，或无法核对控件数量。请检查窗口布局。",
    "NO_GRANT": "此窗口或操作没有有效的一次性授权。请核对窗口和授权范围。",
    "IPC_FAILED": "GinnoAX 通信中断、超时或响应无效。请人工核对窗口状态，不要重放。",
    "BAD_REPLY": "GinnoAX 回执未通过校验，请人工核对窗口状态，不要重放。",
    "BAD_FRAME": "GinnoAX 响应不完整或过大，请人工核对窗口状态，不要重放。",
    "BAD_PREPARE": "GinnoAX 的操作确认信息未通过校验，已停止。",
    "NATIVE_ERROR": "GinnoAX 无法完成请求。请人工核对窗口状态，不要重放。",
    "OFFSCREEN": "目标区域超出可见屏幕，请检查窗口位置。",
    "NO_DISPLAY": "没有找到可用显示器，请核对桌面状态。",
    "STALE_PROCESS": "无法核验 GinnoAX 或运行时进程，请核对安装包和运行状态。",
    "STALE_PREPARE": "原生操作的确认票据已失效。请核对窗口状态，不要重放。",
    "TCC": "DSH 的辅助功能或录屏预检未通过。",
    "LOCKED": "桌面锁定或状态未知。",
    "UNSUPPORTED": "该平台或提供方不支持。",
    "LAUNCH_CONSENT": "选择 DSH 应用可能后台启动 TextEdit，需要用户明确同意。",
    "NO_APP": "请先打开并显示系统文本编辑窗口，再重新查找。",
    "MULTIPLE_APPS": "发现多个文本编辑进程，请重新开启并手动指定进程号。",
    "NO_WINDOW": "没有可唯一识别的 TextEdit 窗口。",
    "STALE": "目标、授权或会话已变化。",
    "protocol": "无法核验官方 cua-mcp 服务或响应。",
    "FAILED": "操作未完成，请核对目标，禁止自动重试。",
    "NO_SCROLL": "需要唯一可测量的滚动区及 AX 向下翻页支持。",
    "BUSY": "同一会话已有请求。",
    "PREPARE_UNAVAILABLE": "缺少 Prepare 上下文。",
    **dsh._HINTS,
}


@dataclass
class Session:
    sid: str
    backend: str
    generation: str = field(default_factory=lambda: secrets.token_hex(16))
    stack: AsyncExitStack = field(default_factory=AsyncExitStack)
    client: object = None
    windows: dict = field(default_factory=dict)
    key: str = ""
    operation: str = ""
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None
    stage: str = "probe"
    possible: bool = False
    interrupted: bool = False
    owner: object = None
    expires: float = field(default_factory=lambda: time.monotonic() + 180)

    def valid(self):
        return (
            time.monotonic() < self.expires
            and _sessions.get(self.sid) is self
            and self.owner is server_shared._SESSIONS.get(self.sid)
            and self.owner is not None
            and cua_access.ui_attached(self.sid)
            and cua_access.root_session(self.sid) == self.sid
        )

    def guard(self):
        if not self.valid():
            raise Denied("STALE")

    def view(self):
        return dict(
            backend=self.backend,
            generation=self.generation,
            stage=self.stage,
            busy=bool(self.task),
            target="com.apple.TextEdit",
            operation=self.operation,
            window=self.key,
            windows=[
                dict(window=k, bounds=v.bounds if self.backend == "native" else v)
                for k, v in self.windows.items()
            ],
        )


_sessions: dict[str, Session] = {}


def revision(sid):
    state = _sessions.get(sid)
    return state.generation if state and state.stage == "granted" else ""


def _error(exc, s: Session):
    code = (
        exc.code
        if isinstance(exc, prepare.Veto)
        else str(exc)
        if isinstance(exc, (Denied, dsh.DshDenied))
        else "FAILED"
    )
    if code not in HINTS and code not in (
        "PREPARE_DENIED",
        "PREPARE_TIMEOUT",
        "PREPARE_STALE",
        "PREPARE_REPLAY",
        "PREPARE_ERROR",
        "PREPARE_CANCELLED",
        "WINDOW_CHANGED",
        "USER_ACTIVE",
        "STALE_REFERENCE",
        "INPUT_BUSY",
    ):
        code = "FAILED"
    # Only fixed protocol fields and the allowlisted code belong in diagnostics. Never log
    # the exception, helper response, session ID, window metadata, or authorization tokens.
    if s.backend == "native":
        log.warning(
            "native_cua_failed stage=%s operation=%s code=%s possible=%s",
            s.stage, s.operation or "none", code, s.possible,
        )
    return dict(
        stage="closed",
        code=code,
        hint=HINTS.get(code, HINTS["FAILED"]),
        evidence=(UNKNOWN if s.possible else REJECTED.with_reason(code)).public(),
    )


async def close(s):
    if _sessions.get(s.sid) is not s:
        return
    del _sessions[s.sid]
    if s.timer:
        s.timer.cancel()
    if s.task and s.task is not asyncio.current_task():
        s.interrupted = True
        s.task.cancel()
        await asyncio.gather(s.task, return_exceptions=True)
    await asyncio.shield(s.stack.aclose())


async def _prepare(s):
    a = prepare.current()
    if not a or a.sid != s.sid or (a.expected and a.expected != s.generation):
        raise Denied("PREPARE_UNAVAILABLE")
    await prepare.run(NAMES[s.backend], s.backend)
    a.check()
    s.guard()


async def _setup(s, body):
    if body.command == "enable":
        if sys.platform != "darwin":
            raise Denied("UNSUPPORTED")
        if s.backend == "native":
            s.client = await s.stack.enter_async_context(NativeClient(enabled=True))
            if (await s.client.preflight()).get("ax") is not True:
                raise Denied("AX_DENIED")
        else:
            home = paths.home() / "cua-dsh-textedit"
            s.client = await s.stack.enter_async_context(dsh.desktop(home))
        s.stage = "select"
    elif body.command == "select" and s.stage == "select":
        if s.backend == "native" and not body.allow_launch:
            if body.pid is not None and not 1 < body.pid <= 2_147_483_647:
                raise Denied("STALE_APP")
            rows = await s.client.select(body.pid)
            if len({(w.pid, w.birth, w.signer, w.cdhash) for w in rows}) > 1:
                raise Denied("STALE")
            s.windows = {
                w.generation: w
                for w in rows
                if w.bundle == "com.apple.TextEdit" and (body.pid is None or w.pid == str(body.pid))
            }
            if len(s.windows) != len(rows):
                raise Denied("STALE")
        elif s.backend == "dsh" and not body.allow_launch:
            raise Denied("LAUNCH_CONSENT")
        elif s.backend == "dsh" and not body.pid:
            with prepare.bind(s.sid, server_shared._hooks):
                await _prepare(s)
                s.possible = True
                s.windows = await s.client.select()
                s.possible = False
        bounds = [tuple(w.bounds if s.backend == "native" else w) for w in s.windows.values()]
        if not s.windows or len(set(bounds)) != len(bounds):
            raise Denied("NO_WINDOW")
        s.stage = "authorize"
    elif (
        body.command == "authorize"
        and s.stage == "authorize"
        and body.window in s.windows
        and body.operation
    ):
        s.key, s.operation = body.window, body.operation
        if s.backend == "native":
            w = s.windows[s.key]
            scopes = frozenset({"observe", "act"} if s.operation == "scroll_down" else {"observe"})
            await s.client.authorize(
                w,
                scopes,
                allowed=lambda target, grants: target == w and grants == scopes and s.valid(),
            )
        else:
            s.client.check()
        s.stage = "granted"
    else:
        raise Denied("STALE")
    s.guard()


async def control(sid, body):
    s = _sessions.get(sid)
    if body.command == "status":
        if s and not s.valid():
            await close(s)
            return {"stage": "off", "code": "STALE"}
        return s.view() if s else {"stage": "off"}
    if body.command in ("revoke", "takeover", "stop"):
        if s:
            await close(s)
        return dict(stage="off", outcome="unknown" if s and s.possible else "stopped")
    if s and s.task:
        return {"code": "BUSY", "stage": s.stage}
    if body.command == "enable" and not s and body.backend in NAMES:
        s = Session(sid, body.backend, owner=server_shared._SESSIONS.get(sid))
        _sessions[sid] = s
        s.timer = asyncio.get_running_loop().call_later(180, lambda: asyncio.create_task(close(s)))
    elif not s or body.generation != s.generation or body.backend != s.backend:
        return {"code": "STALE"}
    try:
        return await _run_command(s, body)
    except asyncio.CancelledError:
        # A session close cancels the outstanding HTTP handler. Return a receipt
        # for that request too, but propagate unrelated cancellation (shutdown).
        if not s.interrupted:
            raise
        evidence = UNKNOWN if s.possible else REJECTED
        return dict(stage="off", outcome="unknown" if s.possible else "stopped",
                    evidence=evidence.public())


async def _run_command(s, body):
    if body.command == "execute":
        if s.stage != "granted":
            return {"code": "STALE"}
        with prepare.bind(s.sid, server_shared._hooks):
            result, evidence = await execute(s, s.generation)
        return dict(stage="closed", result=result, evidence=evidence.public())
    s.task = asyncio.current_task()
    try:
        s.guard()
        async with asyncio.timeout(40):
            await _setup(s, body)
    except BaseException as exc:
        await close(s)
        if not isinstance(exc, Exception):
            raise
        return _error(exc, s)
    finally:
        s.task = None
    return s.view()


def _scroll_area(tree):
    areas = [n for n in tree["nodes"] if n["role"] == "AXScrollArea"]
    if (
        len(areas) != 1
        or type(areas[0].get("position")) not in (int, float)
        or not 0 <= areas[0]["position"] <= 1
    ):
        raise Denied("NO_SCROLL")
    return areas[0]


async def _perform(s):
    scroll = s.operation == "scroll_down"
    if s.backend == "dsh":
        if not scroll:
            await s.client.read(s.key)
            return "OBSERVED", VERIFIED
        with _exclusive_input():
            s.possible = True
            result = await s.client.read(s.key, scroll=True)
        return "DISPATCHED_READBACK_" + result, UNVERIFIED
    before = await s.client.observe()
    if not scroll:
        return f"OBSERVED nodes={len(before['nodes'])}", VERIFIED
    area = _scroll_area(before)

    async def confirm(ticket):
        prepare.current().check()
        s.guard()
        s.possible = True
        return True

    receipt = await s.client.act("down", area["ref"], prepare=confirm)
    if receipt.status != "dispatched":
        return "OUTCOME_UNKNOWN", UNKNOWN
    after = _scroll_area(await s.client.observe())
    if after.get("sameArea") is True and after["position"] > area["position"]:
        return "SCROLL_POSITION_INCREASED", VERIFIED
    return "DISPATCHED_NO_INCREASE", UNVERIFIED


async def execute(s, generation):
    if not s or s.task or s.stage != "granted" or s.generation != generation:
        return "STALE", REJECTED
    s.task = asyncio.current_task()
    s.stage = "executing"
    try:
        async with asyncio.timeout(15):
            s.guard()
            await _prepare(s)
            result = await _perform(s)
            s.guard()
            return result
    except Exception as exc:
        error = _error(exc, s)
        return error["code"] + " 禁止重放", UNKNOWN if s.possible else REJECTED.with_reason(
            error["code"]
        )
    finally:
        await close(s)


class Observe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["observe"]


class Scroll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["scroll_down"]


def tools(sid):
    generation = revision(sid)
    if not generation:
        return []
    s = _sessions[sid]

    @tool(
        NAMES[s.backend],
        args_schema=Observe if s.operation == "observe" else Scroll,
        response_format="content_and_artifact",
        description=f"仅执行一次用户已授权的 {s.backend} TextEdit 单窗口 {s.operation}。只返回脱敏回执。不可重试、切换后端或推断未核验的效果。",
    )
    async def run_window(operation: str):
        return await execute(_sessions.get(sid), generation)

    return [run_window]
