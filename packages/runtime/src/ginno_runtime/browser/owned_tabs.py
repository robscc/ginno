"""Bind close authority to a successful creation on one browser connection."""
from __future__ import annotations

import re
from weakref import WeakValueDictionary

from ..held_resources import Conflict, Lease
from .relay import RelayError, RelayRejected

_tabs: WeakValueDictionary[str, Lease] = WeakValueDictionary()


def created(owner: str | None, result: object, *, relay=None, ws=None, invoke=None, profile=None) -> None:
    match = re.fullmatch(r"Created tab tabId=(\d+)", result) if isinstance(result, str) else None
    if not owner or not match:
        return
    tid = int(match[1])
    key = f"extension:{tid}" if relay else f"profile:{tid}"
    tab = profile.tabs.get(tid) if profile else None

    def valid() -> bool:
        if relay:
            return ws is not None and relay.ws is ws and relay.connected
        return (tab is not None and profile.connected and profile.tabs.get(tid) is tab
                and profile.conn is tab.conn)

    async def close() -> None:
        if not valid() or _tabs.get(key) is not lease:
            raise RuntimeError("tab replaced")
        if relay:
            from .dispatch import active
            guard = active.get()
            reply = await invoke("browser_tabs_close", guard.args if guard else {"tabId": tid},
                                 **({"before_send": guard} if guard else {}))
            if reply.get("isError") or not any(
                block.get("text") == f"Closed tab {tid}" for block in reply.get("content", [])
            ):
                raise RuntimeError("unconfirmed tab close")
        else:
            await profile.close_tab(tid)

    if previous := _tabs.get(key):
        previous.finish("标签身份已变化，已取消旧的关闭权限。")
    lease = _tabs[key] = Lease(owner, "browser_tab", key, close, valid)


def check(key: str) -> None:
    lease = _tabs.get(key)
    if lease and (row := lease.snapshot()).state in ("quarantined", "releasing"):
        raise RelayRejected(row.reason or "标签正在关闭，请刷新标签列表。")


def handoff(owner: str | None, key: str) -> None:
    if lease := _tabs.get(key):
        row = lease.snapshot()
        if row.state == "releasing" or (not row.released_at and row.session_id != owner):
            raise RelayError("标签正在关闭或属于其他会话，无法接管。")
        lease.finish("用户已接管，请在浏览器中手动关闭标签。")


def require_owned(owner, key):
    lease = _tabs.get(key)
    if not lease or lease.row.session_id != owner or lease.row.state != "held":
        raise RelayRejected("只能关闭本会话创建且未被接管的标签。请检查会话资源列表。")
    return lease


async def close_owned(owner: str | None, key: str) -> str:
    lease = require_owned(owner, key)
    try:
        row = await lease.release("release", report_timeout=True)
    except Conflict as exc:
        raise RelayRejected(str(exc)) from None
    if row.state != "released":
        raise RelayError(row.reason or "尚未确认标签关闭。")
    return f"Closed tab {key.split(':')[1]}"
