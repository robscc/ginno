"""Session-bound CDP over the desktop shell's inherited Unix socket."""

import asyncio
import itertools
import json
import logging
import os
import secrets
import socket
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from ginno_runtime.browser import activity, routing
from ginno_runtime.browser.access import ControlNeeded, origin
from ginno_runtime.connectors.events import connector_events
from ginno_runtime.browser.cdp import CDPError, TabSession
from ginno_runtime.browser.dispatch import check_profile
from ginno_runtime.browser.executor import ProfileBackend
from ginno_runtime.cua_access import Blocked, access, ui_attached
from ginno_runtime.lang import t
from ginno_runtime.browser.relay import RelayRejected
from ginno_runtime.tools import browser_tools


_ACQUIRE_WAIT_S = 5.0
_ACQUIRE_RETRY_S = 0.12
_RETRY_STATES = {
    "opening",
    "loading",
    "pane_hidden",
    "window_hidden",
    "stale_layout",
    "foreground_required",
}


def _unavailable(state: str, sid: str, turn: str) -> Blocked:
    reasons = {
        "foreground_required": t(
            "Bring Ginno to the foreground. Starting in the background requires both automatic control and background operation for this chat.",
            "Ginno 不在前台。请切回 Ginno，或在本会话的浏览器授权中同时开启自动接管和后台操作。",
        ),
        "loading": t("The browser tab is still loading.", "当前标签仍在加载，请等页面加载完成。"),
        "load_failed": t(
            "The page failed to load. Check the browser tab.",
            "当前标签加载失败，请检查页面或网络。",
        ),
        "window_hidden": t(
            "Show the Ginno window first.", "Ginno 窗口已隐藏或最小化，请先恢复窗口。"
        ),
        "pane_hidden": t(
            "Open a visible browser tab in this chat.",
            "本会话没有可见的浏览器标签，请展开浏览器并选中标签。",
        ),
        "stale_layout": t(
            "Browser layout updates stopped. Reopen the pane.",
            "浏览器页面的可见状态已过期，请重新展开浏览器。",
        ),
        "disconnected": t("The built-in browser is disconnected.", "内置浏览器连接已断开。"),
        "opening": t("The built-in browser is still opening.", "内置浏览器正在打开，请稍后再试。"),
        "transport": t(
            "Browser communication failed. No web action dispatched.",
            "内置浏览器通信异常，未派发网页操作。",
        ),
    }
    logging.getLogger(__name__).info(
        "browser_acquire_unavailable session=%s turn=%s reason=%s", sid, turn, state
    )
    return Blocked(f"BROWSER_UNAVAILABLE {reasons[state]}")


@dataclass(frozen=True)
class Selection:
    sid: str
    tid: int
    epoch: int
    url: str
    control: tuple[str, int, int] | None = None

    @property
    def identity(self):
        return f"cef:{self.tid}:{self.epoch}"


class PaneConnection:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.closed = False
        self.seq = itertools.count(1)
        self.lock = asyncio.Lock()
        self.bound = ContextVar("cef_selection")

    async def rpc(self, sid, **payload):
        async with self.lock:
            async with asyncio.timeout(6):
                # Check after the IPC queue. Never replay an uncertain command.
                if method := payload.get("method"):
                    check_profile(method, payload.get("params"))
                # Recheck both preferences after queueing. A connection-only grant
                # may continue an existing handoff but cannot start in the background.
                payload["background"] = routing.get(sid).background
                if "acquire" in payload:
                    payload["backgroundStart"] = (
                        payload.get("backgroundStart") is True
                        and payload["background"]
                        and routing.automatic_scope(sid) == "tab"
                    )
                mid = next(self.seq)
                self.writer.write(json.dumps(dict(payload, id=mid, sid=sid)).encode() + b"\n")
                await self.writer.drain()
                while True:
                    line = await self.reader.readline()
                    if not line:
                        self.closed = True
                        raise CDPError("CEF disconnected")
                    reply = json.loads(line)
                    if reply["id"] != mid:
                        continue  # Late reply after cancellation, never reuse it.
                    if not reply["ok"]:
                        raise CDPError("CEF session, document or control changed")
                    return reply["result"]

    async def targets(self):
        sel = self.bound.get()
        value = await self.rpc(sel.sid)
        if (value["id"], value["epoch"], value["url"]) != (sel.tid, sel.epoch, sel.url):
            raise CDPError("CEF document changed")
        return [{"targetId": sel.identity, "url": sel.url}]

    async def send(self, method, params=None, session_id=None, timeout_s=30):
        sel = self.bound.get()
        if session_id != sel.identity or method not in {
            "Runtime.evaluate",
            "Page.getFrameTree",
            "Page.captureScreenshot",
            "Page.navigate",
            "Input.dispatchMouseEvent",
            "Input.dispatchKeyEvent",
            "Input.insertText",
        }:
            raise CDPError("Unsupported or stale CEF operation")
        result = await self.rpc(
            sel.sid,
            tid=sel.tid,
            epoch=sel.epoch,
            url=sel.url,
            method=method,
            params=params or {},
        )
        if method != "Page.navigate":
            await self.targets()
        return result

    async def close(self):
        self.closed = True
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except OSError:
            pass


class LocalTab(TabSession):
    async def inject_scripts(self, sources):
        # The CEF view can be taken over at any time. Never install persistent
        # script hooks on documents that the caller has not been granted.
        for src in sources:
            await self.eval_js(src, await_promise=False)


class PaneBackend(ProfileBackend):
    name = "embedded"

    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.pending = set()
        # An explicit UI handoff or an existing local automatic-control grant.
        # The runtime never accepts a takeover ID from model arguments.
        self.control_turns: dict[str, str] = {}
        self.approved_control: tuple[str, str, int, int] | None = None

    async def ensure_running(self):
        if not self.connected:
            raise CDPError("CEF unavailable")

    def check_selection(self, selection: Selection) -> None:
        """Optional additional constraint for deterministic integration tests."""

    def remember_turn(self, sid, turn):
        from ginno_runtime import server_shared

        # Switching to another live chat must not erase the user's takeover
        # in the previous one. Drop old turn IDs as those turns finish.
        self.control_turns = {
            k: v
            for k, v in self.control_turns.items()
            if server_shared._RUNNING_TURNS.get(k) == v or k == sid
        }
        self.control_turns[sid] = turn

    async def acquire_authorized(self, sid, turn, scope, tab_id):
        """Acquire a visible tab once for this local turn. No input is replayed."""
        from ginno_runtime import server_shared

        if self.control_turns.get(sid) == turn or sid in browser_tools._handoff_owners.values():
            raise Blocked("USER_ACTIVE 用户已接管或隐藏浏览器，本轮停止操作。")
        pref = routing.get(sid)
        request = secrets.token_hex(16)
        skin = dict(
            request=request,
            background=pref.background,
            accent=[139, 92, 246],
            status=t("Agent in control", "智能体操作中"),
            take=t("Take over", "我来接管"),
        )
        payload = {
            "acquire": skin,
            "readiness": True,
            "backgroundStart": scope == "tab" and pref.background,
        }
        if tab_id is not None:
            if type(tab_id) is not int or tab_id < 1:
                raise Blocked("CUA_TARGET_UNKNOWN")
            payload["tid"] = tab_id

        def check():
            if (
                not turn
                or server_shared._RUNNING_TURNS.get(sid) != turn
                or not ui_attached(sid)
                or routing.get(sid) != pref
                or routing.selected(sid) != self.name
                or routing.cdp_backend(self.name) is not self
                or scope not in ("tab", "connection")
                or routing.automatic_scope(sid) != scope
                or not browser_tools.load_browser_config().enabled
            ):
                raise Blocked("CUA_STALE 浏览器、会话或授权已变化。")

        deadline = asyncio.get_running_loop().time() + _ACQUIRE_WAIT_S
        while True:
            check()
            try:
                result = await self.conn.rpc(sid, **payload)
                if isinstance(result, dict):
                    # Pin the visible panel even for browser_tabs_context, which
                    # does not carry a tab id. Never follow a switch during a wait.
                    ticket = result.get("viewGeneration")
                    if ticket is not None:
                        if (
                            type(ticket) is not int
                            or ticket < 0
                            or payload.setdefault("viewGeneration", ticket) != ticket
                        ):
                            raise Blocked("CUA_STALE 浏览器标签已切换。")
                    result = result.get("state")
                if not isinstance(result, str):
                    raise Blocked("CUA_STALE 无效的浏览器状态。")
                if result in ("acquired", "owned"):
                    self.remember_turn(sid, turn)
                    info = await self.conn.rpc(sid)
                    check()
                    if (
                        info.get("continuous") is True
                        and info.get("controlRequest") == request
                        and type(info.get("controlEpoch")) is int
                        and type(info.get("id")) is int
                        and (tab_id is None or info["id"] == tab_id)
                    ):
                        if scope == "tab":
                            self.approved_control = (sid, request, info["id"], info["controlEpoch"])
                        return
                    if result == "owned":
                        return
                    raise Blocked("CUA_STALE 接管时标签已变化。")
            except Blocked:
                raise
            except (CDPError, TimeoutError, OSError):
                reason = "disconnected" if self.conn.closed else "transport"
                raise _unavailable(reason, sid, turn) from None
            if result == "handoff":
                raise Blocked("USER_ACTIVE 浏览器正在等待用户交回。")
            if result in ("disconnected", "load_failed"):
                raise _unavailable(result, sid, turn)
            if result not in _RETRY_STATES:
                raise Blocked("CUA_STALE 浏览器标签不可用或已变化。")
            if asyncio.get_running_loop().time() >= deadline:
                raise _unavailable(result, sid, turn)
            # Only retry explicit non-dispatch replies. Never replay an action.
            await asyncio.sleep(_ACQUIRE_RETRY_S)

    async def bind_foreground(self, sid, name, args):
        if name not in {
            "browser_read_page",
            "browser_page_text",
            "browser_find",
            "browser_computer",
            "browser_form_input",
            "browser_tabs_context",
            "browser_navigate",
            "browser_handoff",
        }:
            raise Blocked("CEF_UNSUPPORTED Use the browser toolbar for tab management.")
        try:
            info = await self.conn.rpc(sid)
        except (TimeoutError, OSError):
            raise Blocked("BROWSER_UNAVAILABLE 内置浏览器连接中断，请检查连接。") from None
        except CDPError:
            if self.conn.closed:
                raise Blocked("BROWSER_UNAVAILABLE 内置浏览器已断开。") from None
            from ginno_runtime import server_shared

            pref = routing.get(sid)
            if sid in self.control_turns and self.control_turns[
                sid
            ] == server_shared._RUNNING_TURNS.get(sid):
                raise Blocked("USER_ACTIVE 用户已接管或隐藏浏览器，本轮停止操作。") from None
            if pref.reveal and routing.selected(sid) == "embedded":
                # Revealing the current chat must never click Give or retry a tool.
                connector_events().emit("browser_reveal", {"sessionId": sid})
            raise ControlNeeded("CEF_USER_CONTROL 当前页面由用户控制。") from None
        tid = info["id"]
        if args.get("tabId", tid) != tid:
            raise Blocked("CEF_STALE 请重新确认当前标签页。")
        control = self._control(info)
        sel = Selection(sid, tid, info["epoch"], info["url"], control)
        self.check_selection(sel)
        if control:
            from ginno_runtime import server_shared

            if turn := server_shared._RUNNING_TURNS.get(sid):
                self.remember_turn(sid, turn)
        self.conn.bound.set(sel)
        tab = self.tabs.get(tid)
        if tab is None or tab.session_id != sel.identity:
            self.tabs.clear()
            self._screenshot_ctx.clear()
            self.tabs[tid] = LocalTab(self.conn, sel.identity, sel.identity, sel.url, info["title"])
            track = activity.tracks["embedded"]
            if tid in track.tabs:
                track.invalidate(tid, "navigation")

        return sel

    @staticmethod
    def _control(info):
        if (
            info.get("continuous") is True
            and type(info.get("id")) is int
            and type(info.get("controlEpoch")) is int
            and isinstance(info.get("controlRequest"), str)
        ):
            return info["controlRequest"], info["id"], info["controlEpoch"]
        return None

    def has_control(self, sid, selection):
        return bool(
            selection.control
            and selection.sid == sid
            and self.approved_control == (sid, *selection.control)
        )

    async def tabs_context(self):
        sel = self.conn.bound.get()
        await self.conn.targets()
        return [{"tabId": sel.tid, "url": sel.url}]

    async def navigate(self, tab_id, url, force=False):
        # A read of the new document always requires a fresh binding.
        tab = await self._tab(tab_id)
        sel = self.conn.bound.get()
        # Chromium serializes https://host as https://host/. Keep the exact
        # path, query and fragment in the acknowledgement and reject redirects.
        parts = urlsplit(url)
        suffix = url[len(parts.scheme) + 3 + len(parts.netloc) :]
        url = origin(url) + ("" if parts.path else "/") + suffix
        started = asyncio.get_running_loop().time()
        result = await tab.cmd("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise CDPError("Navigation failed")
        async with asyncio.timeout(10):
            while not await self.conn.rpc(sel.sid, tid=tab_id, epoch=sel.epoch, confirm=url):
                await asyncio.sleep(0.1)
        elapsed = asyncio.get_running_loop().time() - started
        continuous = False
        if self.has_control(sel.sid, sel):
            try:
                current = await self.conn.rpc(sel.sid)
                continuous = (
                    current.get("continuous") is True
                    and (
                        current.get("controlRequest"),
                        current.get("id"),
                        current.get("controlEpoch"),
                    )
                    == sel.control
                )
            except (TimeoutError, CDPError, OSError):
                pass
        return {"url": url, "durationS": round(elapsed, 2), "title": "", "continuous": continuous}

    async def handoff_foreground(self):
        sel = self.conn.bound.get()
        # Issue a fresh, private receipt for just this wait. Neither a normal
        # single-page Give nor unrelated tab activity can renew a tab grant.
        receipt = secrets.token_hex(16) if sel.control else None
        payload = dict(resumeId=receipt, controlEpoch=sel.control[2]) if sel.control else {}
        approved = self.has_control(sel.sid, sel)
        pref = routing.get(sel.sid)
        store = access()
        grant = (
            store.snapshot(sel.sid, ("embedded", f"embedded-auto:{sel.sid}")) if approved else None
        )
        try:
            await self.conn.rpc(
                sel.sid, tid=sel.tid, url=sel.url, epoch=sel.epoch, method="handoff", **payload
            )
        except (TimeoutError, CDPError, OSError) as e:
            raise RelayRejected("CEF handoff unavailable") from e

        async def wait_for_return(event):
            # Register against the exact event after browser_handoff installs
            # it. Do not let a cancelled waiter resolve a later request.
            task = asyncio.current_task()
            self.pending.add(task)
            try:
                return await self._wait_for_return(sel, event, receipt, pref, grant)
            finally:
                self.pending.discard(task)
                if receipt and not event.is_set() and not self.conn.closed:
                    try:
                        async with asyncio.timeout(1):
                            await self.conn.rpc(sel.sid, tid=sel.tid, discardReturn=receipt)
                    except (CDPError, OSError, TimeoutError):
                        pass

        return wait_for_return

    async def _wait_for_return(self, sel, event, receipt, pref, grant):
        key = browser_tools.handoff_key(self.name, sel.tid)

        def current_wait():
            return (
                not self.conn.closed
                and not event.is_set()
                and browser_tools._handoff_events.get(key) is event
                and browser_tools._handoff_owners.get(key) == sel.sid
                and routing.embedded_ready()
                and routing.cdp_backend(self.name) is self
                and routing.selected(sel.sid) == self.name
                and routing.get(sel.sid) == pref
            )

        while current_wait():
            await asyncio.sleep(0.2)
            try:
                current = await self.conn.rpc(sel.sid)
            except (CDPError, TimeoutError, OSError):
                continue  # Human still owns the page. Never acquire on their behalf.
            if not current_wait():
                break
            if (
                current["id"] != sel.tid
                or current["epoch"] == sel.epoch
                or current.get("loading")
                or current.get("failed")
            ):
                continue
            if receipt:
                control = self._control(current)
                if (
                    not control
                    or control[0] != receipt
                    or control[2] <= sel.epoch
                    or current.get("agent") is not True
                ):
                    break
                if grant:
                    store = access()
                    if (
                        not self.has_control(sel.sid, sel)
                        or store.snapshot(sel.sid, grant.resources) != grant
                        or store.state(sel.sid, "embedded") == "deny"
                        or not browser_tools.load_browser_config().enabled
                    ):
                        break
                    self.approved_control = (sel.sid, *control)
            # The next operation must bind the new document and check its
            # origin again, including denies and protected-domain policy.
            event.set()
            return True
        return False


def _take_channel(fd: int) -> socket.socket:
    # A socketpair is passed as stdin just for exec. Immediately restore stdin
    # and ensure the duplicate cannot leak through exec into tools or workers.
    dup = os.dup(fd)
    try:
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), fd)
        channel = socket.socket(fileno=dup)
    except BaseException:
        os.close(dup)
        raise
    if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
        channel.close()
        raise ValueError("expected a private Unix stream")
    channel.setblocking(False)
    return channel


@asynccontextmanager
async def desktop_browser():
    if os.environ.pop("GINNO_EMBEDDED_CHANNEL", None) != "stdin-v1":
        yield
        return
    channel = None
    try:
        channel = _take_channel(0)
        reader, writer = await asyncio.open_connection(sock=channel, limit=12 * 1024 * 1024)
        backend = PaneBackend(PaneConnection(reader, writer))
    except (OSError, ValueError):
        if channel is not None:
            channel.close()
        logging.getLogger(__name__).exception("desktop browser transport unavailable")
        # The host advertised native ownership. Do not fall through to Chrome.
        routing.install_embedded(DisconnectedHost())
        try:
            yield
        finally:
            routing.install_embedded(None)
        return
    routing.install_embedded(backend)
    try:
        yield
    finally:
        routing.install_embedded(None)
        for task in list(backend.pending):
            task.cancel()
        await asyncio.gather(*backend.pending, return_exceptions=True)
        await backend.conn.close()


class DisconnectedHost:
    connected = False
