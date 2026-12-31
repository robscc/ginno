"""Resolve the selected tab from browser control-plane data, never page text or arguments."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import idna

from ..code_mode.contract import fingerprint
from ..cua_access import Blocked, Grant, access, root_session
from ..cua_files import FileSnapshot, file_snapshot, revalidate_file
from . import routing
from .relay import RelayRejected, tab_identity


def origin(url: str) -> str:
    if url == "about:blank":
        return url
    if "\\" in url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ValueError
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or "%" in parts.netloc
        or parts.netloc.endswith(":")
    ):
        raise ValueError
    if ":" in host:
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    else:
        host = idna.encode(host, uts46=True).decode("ascii")
        # Reject WHATWG legacy numeric hosts instead of authorizing ambiguous aliases.
        if re.fullmatch(r"(0x[0-9a-f]*|[0-9]+)", host.rstrip(".").split(".")[-1]):
            host = str(ipaddress.IPv4Address(host))
    port = parts.port
    suffix = "" if port in (None, 443 if parts.scheme == "https" else 80) else f":{port}"
    return f"{parts.scheme}://{host}{suffix}"


class ControlNeeded(Blocked):
    """The host is connected, but the user has not handed this tab over."""


@dataclass(frozen=True)
class BrowserSnapshot:
    grant: Grant
    tool: str
    backend: str
    connection: object
    tab_id: int | None
    current: str
    target: str
    files: tuple[FileSnapshot, ...]
    document: tuple = ()
    route_revision: str = ""
    # Private native handoff, never stored in the grant file or metadata.
    control: tuple[str, int, int] | None = None

    def validate_access(self):
        store = access()
        if not self.control:
            store.revalidate(self.grant)
            return
        sid = self.grant.session_id
        if (self.backend != "embedded" or sid != self.grant.root
                or store.snapshot(sid, self.grant.resources) != self.grant
                or routing.selected(sid) != self.backend):
            raise Blocked("CUA_STALE")
        host = routing.cdp_backend(self.backend)
        if host.conn is not self.connection or host.approved_control != (sid, *self.control):
            raise Blocked("CUA_STALE")
        if any(store.state(sid, key) == "deny" for key in self.grant.resources):
            raise Blocked("CUA_DENIED")

    def before_send(self) -> None:
        """Last local check after queueing. The extension rechecks the tab at dequeue."""
        from ..tools.browser_tools import relay_state

        relay = relay_state()
        if (
            "dispatch-check" not in relay.capabilities
            or relay.ws is not self.connection
            or self.grant.resources[0] != f"extension:{relay.browser_client_id}"
        ):
            raise Blocked("CUA_STALE")
        self.check_policy()

    def check_policy(self):
        from ..tools import browser_tools as bt

        if routing.get(self.grant.root).revision != self.route_revision:
            raise Blocked("CUA_STALE 浏览器选择已修改。")
        cfg = bt.load_browser_config()
        if not cfg.enabled or (self.backend == "profile" and cfg.fallback_profile_mode == "off"):
            raise Blocked("CUA_DISABLED")
        if self.tool in bt._ACTION_TOOLS and any(
            bt._sensitive_guard(cfg, site) for site in (self.current, self.target) if site
        ):
            raise Blocked("CUA_PROTECTED")
        self.validate_access()
        for file in self.files:
            revalidate_file(file)


async def _identity(backend, tid):
    if backend == "extension":
        row = await tab_identity(tid)
        if not isinstance(row, dict) or type(row.get("tabId")) is not int or row["tabId"] != tid:
            raise ValueError
        if type(row.get("revision")) is not int:
            raise ValueError
        return origin(row["url"]), (row["revision"], fingerprint(row["url"]))
    profile = routing.cdp_backend(backend)
    tab = profile.tabs.get(tid)
    if not tab or not profile.connected or tab.conn is not profile.conn:
        raise ValueError
    rows = await profile.conn.targets()
    if profile.tabs.get(tid) is not tab:
        raise ValueError
    (url,) = [r["url"] for r in rows if r.get("targetId") == tab.target_id]
    return origin(url), (tab.target_id, id(tab), fingerprint(url))


async def inspect_browser(sid: str, name: str, args: dict, backend: str) -> BrowserSnapshot:
    from ..tools import browser_tools as bt

    root = root_session(sid)
    selection = None
    if backend == "embedded" and access().state(root, backend) == "deny":
        raise Blocked("CUA_DENIED 本机已拒绝内置浏览器。")
    pref = routing.get(root)
    if pref.backend != "auto" and backend != pref.backend:
        raise Blocked("CUA_STALE 浏览器后端已变化。")
    cfg = bt.load_browser_config()
    if not cfg.enabled or (backend == "profile" and cfg.fallback_profile_mode == "off"):
        raise Blocked("CUA_DISABLED 请检查浏览器连接器。")
    relay = bt.relay_state()
    if backend == "extension":
        if not relay.connected:
            raise Blocked("BROWSER_UNAVAILABLE Chrome 扩展未连接，请检查连接器。")
        if not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,128}", relay.browser_client_id or ""
        ):
            raise ValueError
        if not {"tab-identity", "dispatch-check"}.issubset(relay.capabilities):
            raise Blocked("CUA_IDENTITY_UNAVAILABLE 请更新并重载浏览器扩展。")
        connection = relay.ws
        key = "extension:" + str(relay.browser_client_id)
    elif backend in ("profile", "embedded"):
        if backend == "embedded" and not routing.embedded_ready():
            raise Blocked("BROWSER_UNAVAILABLE 内置浏览器未连接。")
        profile = routing.cdp_backend(backend)
        # An embedded host can expose a narrower, per-session foreground tab.
        # Resolve its identity before looking up a tab or preparing an approval.
        if binder := getattr(profile, "bind_foreground", None):
            selection = await binder(sid, name, args)
        connection = profile.conn
        key = backend
    else:
        raise ValueError
    store = access()
    if store.state(root, key) == "deny":
        raise Blocked("CUA_DENIED 请用户检查浏览器后端授权。")
    document = ()
    target = current = ""
    tid = None if name in ("browser_tabs_create", "browser_tabs_context") else args.get("tabId")
    if name in ("browser_navigate", "browser_tabs_create"):
        url = args.get("url", "about:blank")
        if url.strip() in ("back", "forward") or (
            name == "browser_navigate" and url == "about:blank"
        ):
            raise Blocked("CUA_TARGET_UNKNOWN 请提供明确的 HTTP(S) 导航目标。")
        target = origin(bt._normalize_url(url.strip()))
    if name not in ("browser_tabs_create", "browser_tabs_context"):
        if type(tid) is not int or tid <= 0:
            raise ValueError
        current, document = await _identity(backend, tid)
    if (
        backend == "extension"
        and (
            relay.ws is not connection
            or not relay.connected
            or key != f"extension:{relay.browser_client_id}"
        )
    ) or (backend != "extension" and routing.cdp_backend(backend).conn is not connection) or routing.get(root) != pref:
        raise Blocked("CUA_STALE 浏览器已重连，请重新确认。")
    control = None
    if (backend == "embedded" and selection is not None and sid == root
            and profile.has_control(sid, selection)):
        current = origin(selection.url)
        if any(site and site != "about:blank" and not site.startswith("https://")
               for site in (current, target)):
            raise Blocked("CUA_TARGET_UNKNOWN 仅支持 HTTPS。")
        if name == "browser_tabs_context":
            document = (selection.identity,)
        control = selection.control
    keys = [key]
    for site in dict.fromkeys((current, target)):
        if site and site != "about:blank":
            if (control or name in bt._ACTION_TOOLS) and (reason := bt._sensitive_guard(cfg, site)):
                raise Blocked(reason)
            keys.append(f"{key}|{site}")
    files = ()
    if name == "browser_file_upload":
        files = tuple(file_snapshot(sid, path) for path in args["paths"])
        if not files or any(not f.path.is_file() for f in files):
            raise Blocked("CUA_FILE_DENIED 请检查上传文件。")
    grant = store.snapshot(sid, tuple(keys))
    frame = BrowserSnapshot(grant, name, backend, connection, tid, current, target, files,
                            document, pref.revision, control)
    if control:
        frame.validate_access()
    return frame


async def prepare_browser(sid: str, name: str, args: dict, backend: str) -> BrowserSnapshot:
    frame = await inspect_browser(sid, name, args, backend)
    action = args.get("action") if name == "browser_computer" else None
    if not frame.control:
        access().require(sid, frame.grant.resources, name, tab_id=frame.tab_id, action=action)
    return frame


async def revalidate_browser(frame: BrowserSnapshot, name: str, args: dict) -> None:
    frame.validate_access()
    if frame.tool != name or routing.selected(frame.grant.root) != frame.backend:
        raise Blocked("CUA_STALE 工具或浏览器后端已变化，请重新准备。")
    latest = await prepare_browser(frame.grant.session_id, name, args, frame.backend)
    if latest != frame or latest.connection is not frame.connection:
        raise Blocked("CUA_STALE 标签、来源或授权已变化，请重新准备。")


async def authorize(sid: str, name: str, args: dict, backend: str) -> BrowserSnapshot:
    """Final pre-dispatch resolution. No await between the fresh snapshot and enqueue."""
    try:
        from ..hooks import prepare

        if (attempt := prepare.current()) and attempt.expected:
            frame = await inspect_browser(sid, name, args, backend)
            attempt.check()
            if attempt.sid != sid or prepare.browser_target(frame) != attempt.expected:
                raise Blocked("CUA_STALE 审批后目标已变化，请重新观测。")
            frame.validate_access()
        else:
            frame = await prepare_browser(sid, name, args, backend)
        if frame.tab_id is not None:
            from .activity import tracks, WindowTab

            track = tracks[backend]
            state = track.tabs.setdefault(frame.tab_id, WindowTab())
            if state.document and state.document != frame.document:
                track.invalidate(frame.tab_id, "navigation")
            state.document = frame.document
            state.resources = frame.grant.resources
        if frame.target and "url" in args:
            from ..tools.browser_tools import _normalize_url

            args["url"] = _normalize_url(args["url"].strip())
        if frame.files:
            args["paths"] = [str(revalidate_file(f)) for f in frame.files]
        if backend == "extension" and frame.current:
            args["expectedOrigin"] = frame.current
            args["expectedRevision"] = frame.document[0]
        return frame
    except Blocked as exc:
        raise RelayRejected(str(exc)) from None
    except Exception as exc:
        raise RelayRejected("CUA_IDENTITY_UNAVAILABLE 请检查扩展版本和标签，刷新后重试。") from exc
