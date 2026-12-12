"""Who may write to a session on THIS device (cross-device session sync).

A session whose ``sync_import.readonly`` is set is a read-only copy of a
conversation that is being executed on another device. Everything that starts
a turn or rewrites history asks here first; nothing else needs to know why.

Read-only is enforced on the server, at the choke points every writer goes
through, not only by greying out buttons: the UI judgement exists just to
explain the state before the user types.

To work on a read-only copy, fork it (``/fork``): the fork is a new session
with no sync marker, so it is an ordinary editable conversation.
"""

from __future__ import annotations

READONLY_EN = (
    "This session is a read-only copy of one running on another device, so it "
    "can't be changed here. Use /fork to get an editable copy of your own."
)
READONLY_ZH = (
    "这是另一台设备上会话的只读副本，不能在这里继续对话或改动历史。"
    "想接着做，用 /fork 分叉出一份属于这台设备的可编辑副本。"
)


def is_readonly_meta(meta: dict | None) -> bool:
    """Strictly ``True``: a corrupted or hand-edited value ("no", 1, "true")
    must not silently lock a session."""
    imp = (meta or {}).get("sync_import")
    return isinstance(imp, dict) and imp.get("readonly") is True


def readonly_reason(session_id: str) -> str | None:
    """``"sync_readonly"`` when this session must not be written here, else None.

    One index read (cached by file version); a missing session is simply not
    read-only — creation paths that have no meta yet must not be refused.
    """
    if not session_id:
        return None
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if not found or not is_readonly_meta(found[0]):
        return None
    return "sync_readonly"
