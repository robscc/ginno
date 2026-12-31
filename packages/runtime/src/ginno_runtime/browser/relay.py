"""The /extension WS relay — sidecar side (browser-companion-extension-design.md §3).

The companion extension connects here and becomes the preferred browser
backend (扩展轨). Protocol frames are MCP-flavoured JSON-RPC:

    ext → ginno:  {method:"extensionInfo", params:{version,browserType,
                   capabilities,browserClientId}}
    ginno → ext:  {method:"ping"} / {id, method:"tools/invoke",
                   params:{tool, arguments}}
    ext → ginno:  {method:"pong"} / {id, result|error} /
                   {method:"tools/progress", params:{...}}
    ext → ginno:  {method:"stopToolExecution"}  (页内 Stop 按钮)

Tool invocations are buffered with per-command timeouts. The extension runs
page actions in FIFO order and can answer tab-list requests independently.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from fastapi import WebSocket, WebSocketDisconnect

from ginno_runtime import jsonx as json

from ..connectors import registry as conn_registry
from ..connectors.registry import (
    STATUS_CONNECTED,
    STATUS_DISCONNECTED,
    STATUS_ERROR,
)
from ..lang import t
from .activity import Ticket, current_ticket, recheck, tracks

log = logging.getLogger("ginno.browser.relay")

QUEUE_CAP = 128
INVOKE_TIMEOUT_S = 60.0
SCREENSHOT_TIMEOUT_S = 90.0
PROGRESS_CAP_S = 90.0

# 顶掉旧连接前发给它的告别帧(2026-11-18 每秒重连风暴):新版扩展收到后
# 进入长退避"让位",避免与新连接互踢死循环;旧版扩展不认识未知 method、
# 照旧被 close,行为与之前完全一致(按自身退避重连)。
REPLACED_FRAME = {"method": "replaced", "params": {"reason": "superseded"}}


class RelayState:
    """Everything the sidecar knows about the connected extension."""

    def __init__(self) -> None:
        self.ws: WebSocket | None = None
        self.version: str | None = None
        self.browser_type: str | None = None
        self.browser_client_id: str | None = None
        self.capabilities: list[str] = []
        self.transport: str = ""        # "websocket" | "native-messaging"
        self.connected_at: float | None = None
        self._queue: asyncio.Queue[tuple[WebSocket, int, dict, asyncio.Future]] = asyncio.Queue(QUEUE_CAP)
        self._checks: dict[int, Callable] = {}
        self._tickets: dict[int, Ticket] = {}
        self._worker: asyncio.Task | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._progress_cb: Callable[[dict], None] | None = None
        self._stop_flags: set[int] = set()

    @property
    def connected(self) -> bool:
        return self.ws is not None

    def snapshot(self) -> dict:
        return {
            "connected": self.connected,
            "version": self.version,
            "browserType": self.browser_type,
            "browserClientId": self.browser_client_id,
            "capabilities": self.capabilities,
            "transport": self.transport,
            "connectedAt": self.connected_at,
        }


_state = RelayState()


def relay_state() -> RelayState:
    return _state


def set_progress_listener(fn: Callable[[dict], None]) -> None:
    _state._progress_cb = fn


async def invoke_tool(tool: str, arguments: dict,
                      slow: bool = False, *, before_send: Callable[[], None] | None = None) -> dict:
    """Route one tool call to the extension. Raises RelayError on failure."""
    params = {"tool": tool, "arguments": arguments}
    if before_send is not None:
        params["_before_send"] = before_send
    return await _request(params, SCREENSHOT_TIMEOUT_S if slow else INVOKE_TIMEOUT_S)


async def tab_identity(tab_id: int) -> dict:
    """Metadata probe, never routed through the extension tool dispatcher."""
    if "tab-identity" not in _state.capabilities:
        raise RelayRejected("CUA_IDENTITY_UNAVAILABLE 请更新并重载浏览器扩展。")
    return await _request({"tabId": tab_id}, 3.0)


async def _request(params: dict, timeout: float) -> dict:
    ws = _state.ws
    if ws is None:
        raise RelayRejected(t(
            "Browser extension not connected. Open the Connectors page for "
            "installation instructions, or have the user use Ginno's built-in "
            "browser instance.",
            "浏览器扩展未连接。请打开 连接器 页面查看安装指引,"
            "或让用户用 Ginno 自带的浏览器实例。"))
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    mid = _state._next_id
    try:
        _state._queue.put_nowait((ws, mid, params, fut))
        if "tool" in params and (ticket := current_ticket()):
            _state._tickets[mid] = ticket
    except asyncio.QueueFull:
        raise RelayRejected(t("Tool command queue full (QUEUE_FULL), please retry later.",
                           "工具命令队列已满(QUEUE_FULL),请稍后重试。")) from None
    _state._next_id += 1
    try:
        return await asyncio.wait_for(fut, timeout)
    except TimeoutError:
        raise RelayTimeout(t(
            "Extension execution timed out (QUEUE_TIMEOUT). If the page seems "
            "stuck, ask the user to check Chrome.",
            "扩展执行超时(QUEUE_TIMEOUT)。若页面卡住,可让用户检查 Chrome。")
        ) from None
    finally:
        _state._checks.pop(mid, None)
        _state._tickets.pop(mid, None)
        _state._stop_flags.discard(mid)
        if fut.cancelled() and _state._pending.pop(mid, None) is fut:
            asyncio.create_task(_cancel_on_extension(ws, mid))


async def _cancel_on_extension(ws: WebSocket, mid: int) -> None:
    if _state.ws is ws:
        try:
            await ws.send_text(json.dumps({"method": "tools/cancel", "params": {"id": mid}}))
        except Exception:  # noqa: BLE001 — disconnect drops queued work on the extension
            pass


class RelayError(RuntimeError):
    pass


class RelayRejected(RelayError):
    """The action was rejected before browser dispatch."""


class RelayTimeout(RelayError, TimeoutError):
    """Timeout after enqueue. Delivery is unknown."""


async def interrupt_tab(tab_id: int) -> None:
    """Stop queued work on the handed-off tab only, without affecting unrelated sessions."""
    ws = _state.ws
    if ws and "browser-activity" in _state.capabilities:
        try:
            await ws.send_text(json.dumps({"method": "browserHandoff", "params": {"tabId": tab_id}}))
        except Exception:  # disconnect invalidates this generation
            pass


def stop_session(sid: str) -> None:
    """Cancel just this chat's tickets, including work still in the FIFO."""
    ws = _state.ws
    for mid, ticket in tuple(_state._tickets.items()):
        if ticket.session != sid:
            continue
        future = _state._pending.pop(mid, None)
        if future is None:
            _state._stop_flags.add(mid)
        elif not future.done():
            future.set_exception(RelayError("Stopped. Inspect the page; do not replay."))
            if ws is not None:
                asyncio.create_task(_cancel_on_extension(ws, mid))


def request_stop() -> None:
    """页内 Stop 按钮 / 前端停止:中断当前正在执行的扩展调用。"""
    _state._stop_flags.update(_state._pending.keys())
    if _state.connected and _state.ws is not None:
        try:
            asyncio.ensure_future(_state.ws.send_text(json.dumps(
                {"method": "stopToolExecution"})))
        except Exception:  # noqa: BLE001
            pass


def _report_status(detail: str = "", status: str | None = None) -> None:
    reg = conn_registry()
    st = status or (STATUS_CONNECTED if _state.connected else STATUS_DISCONNECTED)
    reg.report(
        "chrome-extension",
        st,
        detail or ("Connected" if _state.connected else "Extension not connected (not installed or disabled)"),
        version=_state.version,
        capabilities=_state.capabilities,
        extra={
            "browserType": _state.browser_type,
            "browserClientId": _state.browser_client_id,
            "transport": _state.transport,
        },
    )


async def _queue_worker() -> None:
    while True:
        ws, mid, params, fut = await _state._queue.get()
        ticket = _state._tickets.get(mid)
        if mid in _state._stop_flags and not fut.done():
            fut.set_exception(RelayRejected("Stopped before dispatch"))
        if fut.done():
            continue
        if _state.ws is not ws:
            fut.set_exception(RelayError(t("Extension connection lost", "扩展连接已断开")))
            continue
        # Private callback is never serialized or taken from tool arguments.
        if check := params.pop("_before_send", None):
            try:
                check()
            except Exception:
                fut.set_exception(RelayRejected("CUA_STALE 授权或资源已变化，请重新准备。"))
                continue
        if ticket:
            try:
                recheck(ticket, params["tool"], params["arguments"])
            except RelayRejected as exc:
                fut.set_exception(exc)
                continue
        if check and "dispatch-check" in _state.capabilities:
            _state._checks[mid] = check
            params['dispatchCheck'] = True
        # A fast reply can arrive before send_text returns.
        _state._pending[mid] = fut
        try:
            method = "tools/invoke" if "tool" in params else "tabs/identity"
            await ws.send_text(json.dumps({"id": mid, "method": method, "params": params}))
        except Exception as e:  # noqa: BLE001
            _state._pending.pop(mid, None)
            if not fut.done():
                fut.set_exception(RelayError(t(f"Failed to send to extension: {e}",
                                               f"发送到扩展失败: {e}")))
        else:
            if fut.cancelled():
                # The caller may have cancelled while this frame was still being sent.
                await _cancel_on_extension(ws, mid)


def _fail_pending() -> None:
    for fut in _state._pending.values():
        if not fut.done():
            fut.set_exception(RelayError(t("Extension connection lost", "扩展连接已断开")))
    _state._pending.clear()


async def extension_endpoint(ws: WebSocket) -> None:
    """FastAPI websocket handler mounted at /extension (and /extension/v2)."""
    await ws.accept()
    prev = _state.ws
    _state.ws = ws
    _state.capabilities = []
    _state.browser_client_id = None  # Never reuse the previous connection identity.
    activity = tracks["extension"]
    generation = activity.reconnect()
    if prev is not None:
        _fail_pending()
        # 先打招呼再关:告诉旧连接"你被取代了"。send 失败无妨(多半已半死)。
        try:
            await prev.send_text(json.dumps(REPLACED_FRAME))
        except Exception:  # noqa: BLE001
            pass
        try:
            await prev.close()
        except Exception:  # noqa: BLE001
            pass
    if _state.ws is not ws:
        return
    _state.transport = "websocket"
    _state.connected_at = time.time()
    _state.capabilities = ["mcp-tools", "fifo-command-queue", "tool-progress"]
    if _state._worker is None or _state._worker.done():
        _state._worker = asyncio.create_task(_queue_worker())

    async def _pinger() -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await ws.send_text(json.dumps({"method": "ping"}))
            except Exception:  # noqa: BLE001
                return

    pinger = asyncio.create_task(_pinger())
    _report_status()
    # 连接即下发当前 tab 可见范围(SW 重启/重连后不丢配置)
    asyncio.create_task(_push_tab_scope())
    try:
        while True:
            raw = await ws.receive_text()
            if _state.ws is not ws:
                break
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            method = msg.get("method")
            if method == "extensionInfo":
                p = msg.get("params") or {}
                _state.version = p.get("version") or p.get("extensionVersion")
                _state.browser_type = p.get("browserType")
                _state.browser_client_id = p.get("browserClientId")
                if isinstance(p.get("capabilities"), list):
                    _state.capabilities = p["capabilities"]
                _report_status("Connected · Chrome"
                               if _state.connected else "Extension not connected")
            elif method == 'tools/ready':
                mid = msg.get('id')
                if type(mid) is not int:
                    continue
                check = _state._checks.pop(mid, None)
                fut = _state._pending.get(mid)
                allow = False
                if check and fut and not fut.done():
                    try:
                        check()
                        allow = True
                    except Exception:
                        fut.set_exception(RelayRejected('CUA_STALE 队列等待后授权或页面已变，请重新观测。'))
                        _state._pending.pop(mid, None)
                await ws.send_text(json.dumps({'method': 'tools/dispatch', 'id': mid, 'allow': allow}))
            elif method == "browserActivity":
                p = msg.get("params")
                if isinstance(p, dict):
                    activity.signal(generation, p.get("tabId"), p.get("windowId"), p.get("kind"))
            elif method == "pong":
                continue
            elif method == "stopToolExecution":
                request_stop()
            elif method == "openInChat":
                # popup「发送此页面」(设计 §7.2 M2):把用户当前浏览的页面
                # 推给 Ginno —— 广播给前端,连接器页出卡片,可预填进聊天。
                try:
                    from ..connectors.events import connector_events

                    p = msg.get("params") or {}
                    connector_events().emit("page_pushed", {
                        "url": p.get("url") or "",
                        "title": p.get("title") or "",
                        "favIconUrl": p.get("favIconUrl") or "",
                        "pushedAt": time.time(),
                    })
                except Exception:  # noqa: BLE001
                    log.exception("openInChat handling failed")
            elif method == "tools/progress":
                if _state._progress_cb:
                    try:
                        _state._progress_cb(msg.get("params") or {})
                    except Exception:  # noqa: BLE001
                        pass
            elif isinstance(msg.get("id"), int | float):
                mid = int(msg["id"])
                fut = _state._pending.pop(mid, None)
                if fut is None or fut.done():
                    continue
                if "error" in msg:
                    err = msg["error"] or {}
                    error_type = RelayRejected if err.get("code") in ("USER_ACTIVE", "CUA_STALE") else RelayError
                    fut.set_exception(error_type(
                        f"{err.get('code', 'EXTENSION_ERROR')}: {err.get('message', '')}"))
                else:
                    fut.set_result(msg.get("result") or {})
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("extension relay ended: %s", e)
    finally:
        pinger.cancel()
        if _state.ws is ws:
            activity.reconnect()
            _state.ws = None
            _fail_pending()
            _report_status(status=STATUS_DISCONNECTED)


def note_extension_error(detail: str) -> None:
    _report_status(detail, status=STATUS_ERROR)


async def push_config(params: dict) -> bool:
    """Push connector config to the extension (tab 可见范围等,设计 §3).

    Returns False when no extension is connected (it'll get the config
    on next connect — extension_endpoint pushes it after accept)."""
    ws = _state.ws
    if ws is None:
        return False
    try:
        await ws.send_text(json.dumps({"method": "configChanged",
                                       "params": params}))
        return True
    except Exception:  # noqa: BLE001 — 断线瞬间发送失败无妨,重连会补推
        return False


async def _push_tab_scope() -> None:
    """Send the chrome-extension connector's tab_scope to the live extension."""
    try:
        from ..connectors.registry import registry

        scope = (registry().read_config("chrome-extension") or {}).get(
            "tab_scope", "group")
        await push_config({"tabScope": scope})
    except Exception:  # noqa: BLE001 — 配置推送是尽力而为
        log.exception("tab_scope push failed")
