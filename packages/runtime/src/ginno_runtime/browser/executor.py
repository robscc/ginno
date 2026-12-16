"""Browser backends: the executor abstraction behind the browser_* tools.

browser-companion-extension-design.md §7.1 — ``BrowserBackend`` is the
interface the tool layer talks to; two implementations:

- ``ProfileBackend`` (B 轨): Ginno launches a dedicated real Chrome
  (``--user-data-dir=~/.ginno/browser-profile``) and speaks CDP directly
  through :mod:`.cdp`. Zero install, isolated login state.
- ``RelayBackend`` (扩展轨): forwards tool invocations to the companion
  extension over the ``/extension`` WS relay (see :mod:`.relay`). Lives in
  the user's real browser with their logins.

Tool code never imports either directly — it goes through
:func:`get_backend` which prefers the extension when its connector is
connected and falls back per ``fallback_profile_mode``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import socket
import struct
import subprocess
import time
from typing import Any

from ..lang import t
from . import profile_activity, scripts
from .activity import tracks
from .cdp import CDPConnection, CDPError, TabSession
from .config import BrowserConfig, load_browser_config, profile_dir

log = logging.getLogger("ginno.browser")

CONSOLE_CAP = 1000
NETWORK_CAP = 500
SCREENSHOT_QUALITY = {"low": 5, "medium": 40, "high": 60}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_chrome(cfg: BrowserConfig | None = None) -> str | None:
    """Locate a Chrome-family executable (macOS first, then PATH)."""
    cfg = cfg or load_browser_config()
    if cfg.chrome_path:
        return cfg.chrome_path
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ]
    for c in candidates:
        if shutil.which(c) or __import__("os").path.exists(c):
            return c
    for name in ("google-chrome", "chrome", "chromium", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Parse JPEG SOFn dimensions (screenshot pixel size, for coord mapping)."""
    i = 2
    n = len(data)
    while i + 8 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + seg_len
    return None


def single_run_js(code: str) -> str:
    """Compile as expression or statements before invoking once.

    The companion also tries a bare statement after an expression throws.
    An anonymous function expression is invalid as a bare statement, so even
    older companions cannot run the body twice on a runtime exception.
    """
    expression = json.dumps("return (" + code + "\n)")
    statements = json.dumps(code)
    return ("function(){let run;try{run=new Function(" + expression + ")}"
            "catch(e){if(!(e instanceof SyntaxError))throw e;run=new Function(" + statements + ")}"
            "return run()}()")


class ProfileBackend:
    """B 轨: dedicated-profile Chrome driven over CDP."""

    name = "profile"

    def __init__(self, cfg: BrowserConfig | None = None):
        self.cfg = cfg or load_browser_config()
        self.proc: subprocess.Popen | None = None
        self.conn: CDPConnection | None = None
        self.tabs: dict[int, TabSession] = {}   # tab_id (target_id int suffix?) -> session
        self._tab_by_session: dict[str, int] = {}
        self._next_tab_id = 1
        self._lock = asyncio.Lock()      # serialize tool-level operations
        self._screenshot_ctx: dict[int, dict] = {}
        self._launch_dir = profile_dir()

    # ---- lifecycle ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return bool(self.conn and not self.conn.closed)

    async def ensure_running(self) -> None:
        async with self._lock:
            from .dispatch import active, check_profile
            if guard := active.get():
                check_profile('check')
                if not self.connected and guard.frame.connection is not None:
                    from .relay import RelayRejected
                    raise RelayRejected('CUA_STALE 请重新连接浏览器。')
            if self.connected:
                return
            chrome = find_chrome(self.cfg)
            if not chrome:
                raise CDPError(t(
                    "Chrome not found. Install Google Chrome, or set the Chrome "
                    "executable path in Settings → Connectors → Chrome browser.",
                    "未找到 Chrome。请安装 Google Chrome,或在 设置 → 连接器 → Chrome "
                    "浏览器里填写 Chrome 可执行文件路径。"))
            port = _free_port()
            args = [
                chrome,
                "--user-data-dir=" + str(self._launch_dir),
                f"--remote-debugging-port={port}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=Translate",
                "--window-size=1440,900",
            ]
            if self.cfg.headless:
                args.append("--headless=new")
            args.append("about:blank")
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            self.conn = await CDPConnection.connect_port(port)
            if guard and guard.frame.connection is None and guard.frame.tool == 'browser_tabs_create':
                from dataclasses import replace
                guard.frame = replace(guard.frame, connection=self.conn)
            self.tabs.clear()
            self._tab_by_session.clear()
            self._screenshot_ctx.clear()
            self._generation = tracks["profile"].reconnect()
            self.conn.on(self._on_event)
            await self._adopt_targets()

    async def _adopt_targets(self) -> None:
        for t in await self.conn.targets():
            if t.get("type") == "page":
                await self._attach_target(t.get("targetId"), t.get("url", ""),
                                          t.get("title", ""))

    async def _attach_target(self, target_id: str, url: str, title: str) -> int:
        sid = await self.conn.attach(target_id)
        tab = TabSession(self.conn, target_id, sid, url, title)
        self.tabs[self._next_tab_id] = tab
        self._tab_by_session[sid] = self._next_tab_id
        tab_id = self._next_tab_id
        self._next_tab_id += 1
        await tab.prepare()
        await profile_activity.install(tab, tab_id, self._generation)
        await tab.inject_scripts(scripts.BRIDGE_SOURCES)
        return tab_id

    async def shutdown(self) -> None:
        if self.conn:
            tracks["profile"].reconnect()
            await self.conn.close()
            self.conn = None
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                self.proc.kill()
            self.proc = None
        self.tabs.clear()
        self._tab_by_session.clear()

    # ---- event tap: ring buffers + dialogs + buffer reset on nav -----------

    def _on_event(self, conn: CDPConnection, session_id: str, method: str,
                  params: dict) -> None:
        if conn is not self.conn:
            return
        tab_id = self._tab_by_session.get(session_id)
        if tab_id is None:
            return
        tab = self.tabs.get(tab_id)
        if tab is None:
            return
        if (method == "Page.navigatedWithinDocument" or
                (method == "Page.frameNavigated" and not params.get("frame", {}).get("parentId"))):
            track = tracks['profile']
            if tab_id in track.tabs and self._generation == track.generation:
                track.invalidate(tab_id, 'navigation')
                self._screenshot_ctx.pop(tab_id, None)
        if method == "Runtime.bindingCalled":
            profile_activity.receive(tab, tab_id, self._generation, params)
        elif method == "Runtime.consoleAPICalled":
            args = " ".join(
                str(a.get("value") if a.get("type") in ("string", "number", "boolean")
                    else a.get("description") or a.get("type") or "")
                for a in params.get("args", [])
            )
            tab.console.append({"type": params.get("type", "log"), "args": args,
                                "timestamp": params.get("timestamp", time.time() * 1000)})
            del tab.console[:-CONSOLE_CAP]
        elif method == "Runtime.exceptionThrown":
            d = params.get("exceptionDetails") or {}
            tab.console.append({
                "type": "exception",
                "args": (d.get("exception") or {}).get("description") or d.get("text") or "",
                "timestamp": time.time() * 1000,
            })
            del tab.console[:-CONSOLE_CAP]
        elif method == "Network.requestWillBeSent":
            tab.network.append({
                "requestId": params.get("requestId"),
                "method": (params.get("request") or {}).get("method", "GET"),
                "url": (params.get("request") or {}).get("url", ""),
                "type": params.get("type", "Other"),
                "timestamp": params.get("timestamp", time.time() * 1000),
                "status": None,
            })
            del tab.network[:-NETWORK_CAP]
        elif method == "Network.responseReceived":
            rid = params.get("requestId")
            for r in reversed(tab.network):
                if r.get("requestId") == rid and r.get("status") is None:
                    r["status"] = (params.get("response") or {}).get("status", 0)
                    break
        elif method == "Page.frameNavigated":
            # cross-domain navigation clears the debug buffers (design §4.4)
            url = (params.get("frame") or {}).get("url", "")
            if url:
                host = url.split("://", 1)[-1].split("/", 1)[0]
                if host and tab._origin and host != tab._origin:
                    tab.console.clear()
                    tab.network.clear()
                tab._origin = host
            self._screenshot_ctx.pop(tab_id, None)
        elif method == "Page.javascriptDialogOpening":
            self._handle_dialog(tab_id, params)

    def _handle_dialog(self, tab_id: int, params: dict) -> None:
        dtype = params.get("type", "alert")
        tab = self.tabs.get(tab_id)
        accept = True
        if dtype == "beforeunload":
            accept = bool(tab and tab.beforeunload_policy == "accept")
            if tab:
                tab.beforeunload_result = {"handled": True, "accepted": accept}
        async def _answer() -> None:
            try:
                await tab.cmd("Page.handleJavaScriptDialog", {"accept": accept})
            except CDPError:
                pass
        asyncio.ensure_future(_answer())

    # ---- tab API (what tools call) ------------------------------------------

    async def _tab(self, tab_id: int) -> TabSession:
        await self.ensure_running()
        tab = self.tabs.get(tab_id)
        if tab is None:
            raise CDPError(t(
                f"Invalid tabId={tab_id}. Call browser_tabs_context first to "
                "get the currently available tabs.",
                f"无效 tabId={tab_id}。先用 browser_tabs_context 获取当前可用标签。"))
        return tab

    async def tabs_context(self) -> list[dict]:
        await self.ensure_running()
        out = []
        for tid, tab in sorted(self.tabs.items()):
            try:
                info = await tab.eval_js(
                    "({url: location.href, title: document.title,"
                    " loading: document.readyState !== 'complete'})",
                    await_promise=False,
                )
            except CDPError:
                info = {"url": tab.url, "title": tab.title, "loading": False}
            out.append({"tabId": tid, **(info or {})})
        return out

    async def new_tab(self, url: str = "about:blank") -> dict:
        await self.ensure_running()
        async with self._lock:
            t = await self.conn.new_target(url)
            target_id = t.get("targetId", "")
            tab_id = await self._attach_target(target_id, url, "")
            if url != "about:blank":
                tab = self.tabs[tab_id]
                await tab.wait_load(self.cfg.load_timeout_s)
            return {"tabId": tab_id}

    async def close_tab(self, tab_id: int) -> dict:
        tab = self.tabs.get(tab_id) or await self._tab(tab_id)
        await self.conn.close_target(tab.target_id)
        self.tabs.pop(tab_id, None)
        self._tab_by_session.pop(tab.session_id, None)
        self._screenshot_ctx.pop(tab_id, None)
        return {"closed": tab_id}

    # ---- navigation ----------------------------------------------------------

    async def history(self, tab_id: int, direction: str) -> dict:
        """back/forward with load wait; returns final url/title."""
        tab = await self._tab(tab_id)
        try:
            await tab.eval_js(f"history.{direction}()", await_promise=False)
        except CDPError:
            pass
        await tab.wait_load(self.cfg.load_timeout_s)
        info = await tab.eval_js(
            "({url: location.href, title: document.title})", await_promise=False
        ) or {}
        return info

    async def navigate(self, tab_id: int, url: str, force: bool = False) -> dict:
        tab = await self._tab(tab_id)
        tab.beforeunload_policy = "accept" if force else "dismiss"
        tab.beforeunload_result = None
        start = time.time()
        await tab.cmd("Page.navigate", {"url": url})
        await tab.wait_load(self.cfg.load_timeout_s)
        dur = round(time.time() - start, 1)
        res = tab.beforeunload_result or {}
        info = await tab.eval_js(
            "({url: location.href, title: document.title})", await_promise=False
        ) or {}
        return {"url": info.get("url", url), "title": info.get("title", ""),
                "durationS": dur, **res}

    # ---- input (trusted CDP events, design §5) --------------------------------

    async def _map_coords(self, tab_id: int, x: float, y: float) -> tuple[float, float]:
        ctx = self._screenshot_ctx.get(tab_id)
        if not ctx:
            return x, y
        sx = ctx.get("screenshotWidth") or ctx.get("viewportWidth") or 1
        sy = ctx.get("screenshotHeight") or ctx.get("viewportHeight") or 1
        return (x * ctx["viewportWidth"] / sx, y * ctx["viewportHeight"] / sy)

    async def click(self, tab_id: int, action: str, x: float, y: float,
                    modifiers: int = 0) -> dict:
        tab = await self._tab(tab_id)
        x, y = await self._map_coords(tab_id, x, y)
        button = "right" if action == "right_click" else "left"
        count = {"double_click": 2, "triple_click": 3}.get(action, 1)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers})
        await asyncio.sleep(0.05)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mousePressed", "x": x, "y": y, "button": button,
                       "clickCount": count, "modifiers": modifiers})
        await asyncio.sleep(0.05)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mouseReleased", "x": x, "y": y, "button": button,
                       "clickCount": count, "modifiers": modifiers})
        return {"action": action, "x": round(x), "y": round(y)}

    async def drag(self, tab_id: int, sx: float, sy: float, x: float, y: float,
                   modifiers: int = 0) -> dict:
        tab = await self._tab(tab_id)
        sx, sy = await self._map_coords(tab_id, sx, sy)
        x, y = await self._map_coords(tab_id, x, y)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mouseMoved", "x": sx, "y": sy, "modifiers": modifiers})
        await asyncio.sleep(0.05)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mousePressed", "x": sx, "y": sy, "button": "left",
                       "clickCount": 1, "modifiers": modifiers})
        release_x, release_y = sx, sy
        try:
            await asyncio.sleep(0.05)
            await tab.cmd("Input.dispatchMouseEvent",
                          {"type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers})
            release_x, release_y = x, y
            await asyncio.sleep(0.1)
        finally:
            await tab.cmd("Input.dispatchMouseEvent",
                          {"type": "mouseReleased", "x": release_x, "y": release_y, "button": "left",
                           "clickCount": 1, "modifiers": modifiers})
        return {"dragged": [round(sx), round(sy), round(x), round(y)]}

    async def hover(self, tab_id: int, x: float, y: float) -> dict:
        tab = await self._tab(tab_id)
        x, y = await self._map_coords(tab_id, x, y)
        await tab.cmd("Input.dispatchMouseEvent",
                      {"type": "mouseMoved", "x": x, "y": y})
        return {"hover": [round(x), round(y)]}

    async def scroll(self, tab_id: int, direction: str, amount: int,
                     x: float | None = None, y: float | None = None) -> dict:
        tab = await self._tab(tab_id)
        x, y = await self._map_coords(tab_id, x or 640, y or 360)
        delta = {"up": (0, -100), "down": (0, 100),
                 "left": (-100, 0), "right": (100, 0)}[direction]
        # An unacknowledged wheel event may already have scrolled the page.
        await tab.cmd("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": x, "y": y,
            "deltaX": delta[0] * amount, "deltaY": delta[1] * amount})
        await asyncio.sleep(0.2)
        return {"scrolled": direction, "amount": amount}

    async def type_text(self, tab_id: int, text: str, stop_check=None) -> dict:
        tab = await self._tab(tab_id)
        typed = 0
        for ch in text:
            if stop_check and stop_check():
                break
            if ch in "\n\r":
                await tab.cmd("Input.dispatchKeyEvent", {
                    "type": "keyDown", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
                await tab.cmd("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
            else:
                code = ord(ch)
                await tab.cmd("Input.dispatchKeyEvent", {
                    "type": "keyDown", "key": ch,
                    "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code})
                try:
                    await tab.cmd("Input.dispatchKeyEvent", {
                        "type": "char", "key": ch, "text": ch, "unmodifiedText": ch,
                        "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code})
                finally:
                    await tab.cmd("Input.dispatchKeyEvent", {
                        "type": "keyUp", "key": ch,
                        "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code})
            await asyncio.sleep(0.02)
            typed += 1
        return {"typed": typed}

    KEY_MAP = {
        "return": "Enter", "enter": "Enter", "esc": "Escape", "escape": "Escape",
        "space": " ", "spacebar": " ", "tab": "Tab", "backspace": "Backspace",
        "delete": "Delete", "del": "Delete", "insert": "Insert", "ins": "Insert",
        "home": "Home", "end": "End", "pageup": "PageUp", "pagedown": "PageDown",
        "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
        "ctrl": "Control", "alt": "Alt", "shift": "Shift",
        "cmd": "Meta", "command": "Meta", "meta": "Meta",
    }
    VK_MAP = {
        "Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, "Delete": 46,
        "Insert": 45, "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34,
        "ArrowUp": 38, "ArrowDown": 40, "ArrowLeft": 37, "ArrowRight": 39,
        " ": 32, "Control": 17, "Alt": 18, "Shift": 16, "Meta": 91,
    }

    async def press_key(self, tab_id: int, text: str, repeat: int = 1,
                        stop_check=None) -> dict:
        tab = await self._tab(tab_id)
        parts = [p.strip() for p in text.split("+") if p.strip()]
        main = self.KEY_MAP.get(parts[-1].lower(), parts[-1])
        mods = 0
        for m in parts[:-1]:
            ml = m.lower()
            mods |= {"alt": 1, "ctrl": 2, "control": 2,
                     "meta": 4, "cmd": 4, "command": 4, "shift": 8}.get(ml, 0)
        vk = self.VK_MAP.get(main)
        n = 0
        for _ in range(max(1, min(repeat, 100))):
            if stop_check and stop_check():
                break
            base = {"key": main, "modifiers": mods}
            if vk:
                base.update({"windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
            await tab.cmd("Input.dispatchKeyEvent", {"type": "keyDown", **base})
            await tab.cmd("Input.dispatchKeyEvent", {"type": "keyUp", **base})
            n += 1
        return {"pressed": text, "repeat": n}

    # ---- screenshots (quality ladder + fromSurface fallback, design §5.1) ----

    async def screenshot(self, tab_id: int, quality: str = "low",
                         region: list[float] | None = None) -> dict:
        tab = await self._tab(tab_id)
        q = SCREENSHOT_QUALITY.get(quality, 5)
        vp = await tab.eval_js(
            "({w: window.innerWidth, h: window.innerHeight,"
            " dpr: window.devicePixelRatio || 1})", await_promise=False
        ) or {"w": 1280, "h": 720, "dpr": 1}
        params: dict[str, Any] = {
            "format": "jpeg", "quality": q, "captureBeyondViewport": False}
        if region:
            x, y = await self._map_coords(tab_id, region[0], region[1])
            x2, y2 = await self._map_coords(tab_id, region[2], region[3])
            params["clip"] = {"x": min(x, x2), "y": min(y, y2),
                              "width": abs(x2 - x), "height": abs(y2 - y), "scale": 1}
        data = None
        for from_surface in (True, False):
            try:
                params["fromSurface"] = from_surface
                out = await tab.cmd("Page.captureScreenshot", params)
                data = (out or {}).get("data")
                if data:
                    break
            except CDPError:
                continue
        if not data:
            raise CDPError(t(
                "Screenshot failed: the page may be in an error state; "
                "browser_navigate to a valid page first.",
                "截图失败:页面可能处于错误状态,请先 browser_navigate 到有效页面。"))
        raw = base64.b64decode(data)
        w, h = _jpeg_size(raw) or (vp["w"], vp["h"])
        self._screenshot_ctx[tab_id] = {
            "viewportWidth": vp["w"], "viewportHeight": vp["h"],
            "screenshotWidth": w, "screenshotHeight": h,
        }
        return {"data": data, "mimeType": "image/jpeg",
                "width": w, "height": h,
                "note": f"Screenshot captured ({w}x{h}, quality={quality}, jpeg={q})"}

    # ---- semantic ops (bridge scripts) ----------------------------------------

    async def _eval_bridge(self, tab_id: int, expr: str, *, mutation: bool = False) -> Any:
        """Evaluate a bridge-dependent expression, healing a lost injection once.

        Same defect as the A 轨 fix (extension background.js evalBridge): the
        scripts are registered via Page.addScriptToEvaluateOnNewDocument, which
        does NOT re-fire on an SPA's pushState route change — the new document's
        context has neither __ginnoBridge nor __ginnoAT, so
        ``globalThis.__ginnoBridge && ...`` short-circuits to undefined and the
        op fails with a content-free "bridge unavailable". Re-inject and retry
        exactly once before giving up.
        """
        tab = await self._tab(tab_id)
        if mutation:
            # Only retry installation. An undefined action result cannot prove non-delivery.
            if not await tab.eval_js("Boolean(globalThis.__ginnoBridge && globalThis.__ginnoAT)"):
                await tab.inject_scripts(scripts.BRIDGE_SOURCES)
            return await tab.eval_js(expr)
        out = await tab.eval_js(expr)
        if out is not None:
            return out
        await tab.inject_scripts(scripts.BRIDGE_SOURCES)
        return await tab.eval_js(expr)

    async def read_page(self, tab_id: int, mode: str = "all", depth: int = 15,
                        max_chars: int = 50000, ref_id: str | None = None) -> dict:
        out = await self._eval_bridge(
            tab_id,
            "globalThis.__ginnoAT && __ginnoAT.generate({mode: %r, depth: %d,"
            " max_chars: %d, ref_id: %r})"
            % (mode, depth, max_chars, ref_id or "")
        )
        if not out or "tree" not in out:
            raise CDPError(t(
                "Page accessibility tree unavailable (it may still be loading). "
                "Retry shortly, or browser_navigate first.",
                "页面无障碍树不可用(可能还在加载)。稍等后重试,或先 browser_navigate。"))
        return out

    async def find_elements(self, tab_id: int, query: str, max_results: int = 20) -> dict:
        out = await self._eval_bridge(
            tab_id,
            "globalThis.__ginnoBridge && __ginnoBridge.find(%r, %d)"
            % (query, max_results))
        return out or {"results": []}

    async def form_input(self, tab_id: int, ref: str, value: Any) -> dict:
        out = await self._eval_bridge(
            tab_id,
            "globalThis.__ginnoBridge && __ginnoBridge.fill(%r, %r)" % (ref, value), mutation=True)
        return out or {"success": False, "error": "bridge unavailable"}

    async def page_text(self, tab_id: int, max_chars: int = 50000) -> dict:
        out = await self._eval_bridge(
            tab_id,
            "globalThis.__ginnoBridge && __ginnoBridge.pageText(%d)" % max_chars)
        if out is None:
            return {"error": t(
                "Page text unavailable — the page navigated and dropped the "
                "injected script. Re-run browser_navigate on this tab to "
                "re-establish it (or fall back to browser_js).",
                "正文抽取不可用——页面跳转导致注入的脚本失效。对该 tab 重新"
                "执行一次 browser_navigate 即可恢复(或退回 browser_js)。")}
        return out

    async def eval_js(self, tab_id: int, code: str) -> Any:
        tab = await self._tab(tab_id)
        return await tab.eval_js("(" + single_run_js(code) + ")")

    async def scroll_to(self, tab_id: int, ref: str) -> dict:
        out = await self._eval_bridge(
            tab_id, "globalThis.__ginnoAT && __ginnoAT.coords(%r, true)" % ref, mutation=True)
        if not out:
            raise CDPError(f"Element not found: {ref}. "
                           "Use browser_read_page or browser_find to get a fresh ref.")
        return out

    async def resolve_ref_coords(self, tab_id: int, ref: str) -> dict:
        return await self.scroll_to(tab_id, ref)

    # ---- debug buffers ---------------------------------------------------------

    async def console_messages(self, tab_id: int, pattern: str | None = None,
                               only_errors: bool = False, limit: int = 100) -> list[dict]:
        tab = await self._tab(tab_id)
        import re as _re
        rx = _re.compile(pattern, _re.I) if pattern else None
        rows = [c for c in tab.console
                if (not only_errors or c["type"] in ("error", "exception"))
                and (rx is None or rx.search(c["args"]))]
        return rows[-limit:]

    async def clear_console(self, tab_id: int) -> None:
        from .dispatch import check_profile
        tab = await self._tab(tab_id)
        check_profile('clear')
        tab.console.clear()

    async def network_requests(self, tab_id: int, url_pattern: str | None = None,
                               limit: int = 100) -> list[dict]:
        tab = await self._tab(tab_id)
        rows = [r for r in tab.network
                if not url_pattern or url_pattern in r["url"]]
        return rows[-limit:]

    async def clear_network(self, tab_id: int) -> None:
        from .dispatch import check_profile
        tab = await self._tab(tab_id)
        check_profile('clear')
        tab.network.clear()

    # ---- file upload (ref mode; design §4.5) -----------------------------------

    async def file_upload(self, tab_id: int, ref: str, paths: list[str],
                          trigger_ref: str | None = None) -> dict:
        tab = await self._tab(tab_id)
        attr = "data-ginno-file-ref"
        if not trigger_ref:
            out = await tab.eval_js(
                "globalThis.__ginnoAT && __ginnoAT.elInfo(%r)" % ref)
            info = out or {}
            if not info.get("found"):
                raise CDPError(f"Element not found: {ref}. "
                               "Use browser_read_page or browser_find to get a fresh ref.")
            if info.get("tagName") != "INPUT" or info.get("type") != "file":
                raise CDPError(t(
                    f'browser_file_upload ref "{ref}" resolved to '
                    f'{info.get("tagName")}, which is not a file input. Use '
                    "browser_read_page to find the ref of input[type=file].",
                    f'browser_file_upload 的 ref "{ref}" 解析为 {info.get("tagName")},'
                    "不是文件输入框。请用 browser_read_page 找到 input[type=file] 的 ref。"))
        await tab.eval_js(
            "globalThis.__ginnoAT && __ginnoAT.markRef(%r, %r)"
            % (ref, attr))
        try:
            doc = await tab.cmd("DOM.getDocument")
            node_id = (await tab.cmd("DOM.querySelector", {
                "nodeId": doc["root"]["nodeId"],
                "selector": f'input[type="file"][{attr}="1"]',
            })).get("nodeId")
            if not node_id:
                raise CDPError(t("Could not locate the file input's DOM node.",
                                 "未能定位文件输入框的 DOM 节点。"))
            await tab.cmd("DOM.setFileInputFiles", {"files": paths, "nodeId": node_id})
        finally:
            await tab.eval_js(
                "globalThis.__ginnoAT && __ginnoAT.clearMark(%r, %r)" % (ref, attr))
        # verify the page actually consumed the files
        await asyncio.sleep(0.3)
        # The count-mismatch error text is assembled inside the injected JS,
        # so the localized message pieces are selected here and spliced in.
        count_err = t(
            "'Expected '+names.length+' files, the page actually has '"
            "+files.length+'. Verify the paths exist and are regular files.'",
            "'期望 '+names.length+"
            "' 个文件,页面实际 '+files.length+' 个。请确认路径存在且为普通文件。'")
        check = await tab.eval_js(
            (
                "(function(){var at=globalThis.__ginnoAT;var el=at&&at.resolve(%r);"
                "if(!el||el.tagName!=='INPUT'||el.type!=='file')return {ok:false,"
                "error:'input not found'};var names=(%r||[]).map(function(p){return "
                "String(p).split(/[\\\\/]/).pop()});var files=Array.from(el.files||[]);"
                "if(files.length!==names.length)return {ok:false,error:"
                + count_err + "};"
                "return {ok:true,files:files.map(function(f){return {name:f.name,"
                "size:f.size,type:f.type||''}})}})()"
            ) % (ref, paths))
        if not check or not check.get("ok"):
            raise CDPError((check or {}).get(
                "error", t("File selection verification failed",
                           "文件选择校验失败")))
        return {"ok": True, "files": check.get("files", [])}

    async def resize_window(self, tab_id: int, width: int, height: int) -> dict:
        tab = await self._tab(tab_id)
        # B 轨 is our own window: use window.resizeTo (allowed for the
        # debugger-attached opener-less window Chrome flags us into).
        await tab.eval_js(f"window.resizeTo({width}, {height})", await_promise=False)
        self._screenshot_ctx.pop(tab_id, None)
        return {"resized": [width, height]}


# ---- module-level singleton + backend selection --------------------------------

_profile_backend: ProfileBackend | None = None


def get_profile_backend() -> ProfileBackend:
    global _profile_backend
    if _profile_backend is None:
        _profile_backend = ProfileBackend()
    return _profile_backend
