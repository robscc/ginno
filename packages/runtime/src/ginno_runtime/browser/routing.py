"""Session routing for all browser tool phases. A choice never grants access."""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass
from typing import Literal

from .. import cua_access
from ..session_meta import _IDX_LOCK, _session_meta_patch
from .relay import RelayRejected

Backend = Literal["auto", "embedded", "extension", "profile"]
_embedded = None


def install_embedded(host) -> None:
    """Only the native app launcher supplies a private bridge."""
    global _embedded
    _embedded = host


def embedded_ready() -> bool:
    return bool(_embedded is not None and _embedded.connected)


def cdp_backend(name: str):
    from ..tools import browser_tools as bt

    if name == "profile":
        return bt.get_profile_backend()
    if name == "embedded" and embedded_ready():
        return _embedded
    raise RelayRejected("BROWSER_UNAVAILABLE 内置浏览器未连接，请先打开支持它的桌面版。")


@dataclass(frozen=True)
class Preference:
    backend: Backend = "auto"
    reveal: bool = True
    revision: str = ""
    background: bool = False
    share_login: bool = True

    def resolve(self, extension_connected: bool) -> str:
        if self.backend != "auto":
            return self.backend
        # A native host owns Auto even while disconnected. Never send its page
        # commands to the user's Chrome when the IPC channel drops.
        if _embedded is not None:
            return "embedded"
        return "extension" if extension_connected else "profile"


def get(sid: str | None) -> Preference:
    if not sid:
        return Preference()
    # Only scheduler-established delegation edges inherit the root's preference.
    if sid in cua_access._parents:
        sid = cua_access.root_session(sid)
    found = cua_access._find_meta(sid)
    data = found[0].get("browser_preference") if found else None
    if data is None:
        return Preference()
    if not isinstance(data, dict) or data.get("backend") not in (
        "auto",
        "profile",
        "extension",
        "embedded",
    ):
        raise cua_access.Blocked("BROWSER_SELECTION_INVALID")
    return Preference(
        data["backend"],
        data.get("reveal") is True,
        str(data.get("revision", "")),
        data.get("background") is True,
        data.get("share_login", True) is True,
    )


def selected(sid: str | None) -> str:
    from ..tools import browser_tools as bt

    return get(sid).resolve(bt.relay_state().connected)


def automatic_scope(sid: str) -> str:
    """Keep user consent in the local authority, never in copied session metadata.

    A saved connection grant only covers the connection. Site rules continue
    to apply unless the user explicitly opted in to continuous tab access.
    """
    store = cua_access.access()
    connection = store.state(sid, "embedded")
    choice = store.state(sid, f"embedded-auto:{sid}")
    if connection == "deny" or choice == "deny":
        return "manual"
    if choice == "allow":
        return "tab"
    return "connection" if connection in ("session", "allow") else "manual"


def describe(sid: str) -> dict:
    from ..tools import browser_tools as bt
    from .executor import find_chrome

    choice = get(sid)
    cfg = bt.load_browser_config()
    relay = bt.relay_state()
    return {
        **asdict(choice),
        "effective": choice.resolve(relay.connected),
        "auto": Preference().resolve(relay.connected),
        "enabled": cfg.enabled,
        "embedded": embedded_ready(),
        "auto_control": automatic_scope(sid) == "tab",
        "extension": relay.connected,
        "profile": cfg.fallback_profile_mode != "off" and bool(find_chrome(cfg)),
    }


def update(
    sid: str,
    revision: str,
    backend: Backend,
    reveal: bool,
    *,
    background: bool = False,
    share_login: bool = True,
    auto_control: bool | None = None,
) -> dict:
    from ..tools import browser_tools as bt
    from .activity import tracks

    with _IDX_LOCK:
        previous = get(sid)
        if previous.revision != revision:
            raise cua_access.Stale
        requested = Preference(backend, reveal, revision, background, share_login)
        current_scope = automatic_scope(sid)
        update_control = auto_control is not None and auto_control != (current_scope == "tab")
        if previous == requested and not update_control:
            return describe(sid)
        if backend == "embedded" and not embedded_ready():
            raise cua_access.Blocked("内置浏览器未连接。")
        if backend == "profile" and bt.load_browser_config().fallback_profile_mode == "off":
            raise cua_access.Blocked("独立 Chrome 已停用。")
        if sid in bt._handoff_owners.values():
            raise cua_access.Blocked("请先完成接管。")
        store = cua_access.access()
        if update_control and auto_control and (
            requested.resolve(bt.relay_state().connected) != "embedded"
            or not embedded_ready() or not bt.load_browser_config().enabled
            or store.state(sid, "embedded") == "deny"
        ):
            raise cua_access.Blocked("内置浏览器未启用或本机已拒绝访问。")
        store.prune()
        if any(card.grant.root == sid for card in store.pending.values()):
            raise cua_access.Blocked("请先处理浏览器授权。")
        _, slug = cua_access.local_meta(sid)
        choice = Preference(backend, reveal, secrets.token_hex(12), background, share_login)
        if not _session_meta_patch(slug, sid, {"browser_preference": asdict(choice)}, touch=False):
            raise cua_access.Stale
        if update_control:
            store._apply(sid, (f"embedded-auto:{sid}",), "allow" if auto_control else "deny")
        if _embedded is not None and getattr(_embedded, "approved_control", None):
            if _embedded.approved_control[0] == sid:
                _embedded.approved_control = None
        # A → B → A must not make old refs/coordinates usable again. Leave
        # observations made by other sessions on the same actual tab intact.
        for track in tracks.values():
            track.forget_session(sid)
    return describe(sid)
