"""Who may write to a session on THIS device (cross-device session sync).

A session whose ``sync_import.readonly`` is set is a read-only copy of a
conversation that is being executed on another device. Everything that starts
a turn or rewrites history asks here first; nothing else needs to know why.

Read-only is enforced on the server, at the choke points every writer goes
through, not only by greying out buttons: the UI judgement exists just to
explain the state before the user types.

To work on a read-only copy, fork it (``/fork``): the fork is a new session
with no sync marker, so it is an ordinary editable conversation.

EXECUTION RIGHTS (handoff)
--------------------------
A conversation that moves between devices carries an authority record in its
meta (``sync_authority``)::

    {"lineage": "<device id>/<session id of the FIRST device>", "writable": bool,
     "epoch": 12, "holder": "<device name>"}

``lineage`` names the conversation across devices; every copy of it, on any
device, in any project, shares the line. ``epoch`` rises by one on every
transfer. Exactly one device may write a lineage at a time: the one whose
record says ``writable`` with the highest epoch.

Two devices that cannot both be online can never be made perfectly safe (a
device that is off cannot be told it lost the right). So instead of
pretending, every exchange between two paired devices also swaps authority
tables (:func:`reconcile`): if both sides believe they may write the same
lineage, the higher ``(epoch, device id)`` wins and the other side demotes
itself on the spot. Two writers can therefore still occur — but never
unnoticed, and never for longer than the next exchange.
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


AUTHORITY_KEY = "sync_authority"
IMPORT_KEY = "sync_import"


def authority_of(meta: dict | None) -> dict | None:
    a = (meta or {}).get(AUTHORITY_KEY)
    if isinstance(a, dict) and isinstance(a.get("lineage"), str) and a["lineage"]:
        return a
    return None


def lineage_of(meta: dict | None) -> str:
    """The conversation's cross-device id, or "" if it never left this device."""
    a = authority_of(meta)
    if a:
        return a["lineage"]
    imp = (meta or {}).get(IMPORT_KEY)
    if isinstance(imp, dict) and isinstance(imp.get("lineage"), str):
        return imp["lineage"]
    return ""


def rank(meta: dict | None, own_device_id: str = "") -> tuple[int, str]:
    """Ordering key of an authority record: epoch first, device id breaks ties.
    A record that says "I may write" names no holder (it is us), so the local
    device id stands in — never an empty string, which would lose every tie."""
    a = authority_of(meta) or {}
    return (int(a.get("epoch") or 0), str(a.get("holder_id") or own_device_id))


def holder_name(session_id: str) -> str:
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    a = authority_of(found[0]) if found else None
    return str((a or {}).get("holder") or "") if a and a.get("writable") is False else ""


def project_slugs() -> list[str]:
    from .. import paths

    try:
        return sorted(p.name for p in (paths.home() / "projects").iterdir() if p.is_dir())
    except OSError:
        return []


def find_by_lineage(lineage: str) -> tuple[str, dict] | None:
    """(slug, meta) of THIS device's session in a lineage, wherever it lives.

    Copies are imported into the receiving project while the original stays in
    its own, so the lookup cannot be scoped to one project. When a device holds
    more than one (a fork never carries the marker, so this is rare), the one
    with the authority record wins, then the newest."""
    from ..session_meta import _session_meta_list

    hits = []
    for slug in project_slugs():
        for m in _session_meta_list(slug):
            if lineage_of(m) == lineage:
                hits.append((slug, m))
    if not hits:
        return None
    hits.sort(key=lambda h: (authority_of(h[1]) is not None, h[1].get("created_at") or 0))
    return hits[-1]


def set_authority(slug: str, session_id: str, **fields) -> bool:
    from ..session_meta import _find_meta, _session_meta_patch

    found = _find_meta(session_id)
    current = dict(authority_of(found[0]) or {}) if found else {}
    current.update({k: v for k, v in fields.items() if v is not None})
    return _session_meta_patch(slug, session_id, {AUTHORITY_KEY: current}) is not None


def authority_entries(my_device_id: str, my_name: str) -> list[dict]:
    """This device's authority table, as sent to a peer."""
    out = []
    for slug in project_slugs():
        from ..session_meta import _session_meta_list

        for m in _session_meta_list(slug):
            a = authority_of(m)
            if a:
                out.append({"lineage": a["lineage"], "writable": a.get("writable") is not False,
                            "epoch": int(a.get("epoch") or 0), "device_id": my_device_id,
                            "device": my_name, "session": m.get("id"), "project": slug})
    return out


def reconcile(entries, my_device_id: str) -> list[dict]:
    """Fold a peer's authority table into ours.

    The only decisive case: both sides may write one lineage. The higher
    ``(epoch, device id)`` keeps the right; if that is the peer, OUR session is
    demoted here and now. Returns the lineages this call demoted (the caller
    tells the user). Entries that merely say "the peer is read-only" carry no
    order: they are the peer's state, not a command.
    """
    demoted = []
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or e.get("writable") is not True:
            continue
        lineage = str(e.get("lineage") or "")
        epoch = e.get("epoch")
        if not lineage or not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1:
            continue
        found = find_by_lineage(lineage)
        if not found:
            continue
        slug, meta = found
        a = authority_of(meta)
        if not a or a.get("writable") is False:
            continue  # we already yielded, or never held it
        mine = rank(meta, my_device_id)
        theirs = (epoch, str(e.get("device_id") or ""))
        if theirs <= mine:
            continue  # ours is newer: the PEER yields when it reconciles against us
        set_authority(slug, str(meta["id"]), lineage=lineage, writable=False, epoch=epoch,
                      holder=str(e.get("device") or ""), holder_id=str(e.get("device_id") or ""))
        demoted.append({"lineage": lineage, "session": meta["id"], "project": slug,
                        "holder": str(e.get("device") or "")})
    return demoted


def reason(session_id: str) -> str | None:
    """Alias kept explicit for callers that branch on WHY a session is
    read-only (mirror vs handed off); same result as readonly_reason."""
    return readonly_reason(session_id)


def readonly_reason(session_id: str) -> str | None:
    """``"sync_readonly"`` (mirror), ``"sync_handoff"`` (rights moved to another
    device) or None when this device may write the session.

    One index read (cached by file version); a missing session is simply not
    read-only — creation paths that have no meta yet must not be refused.
    """
    if not session_id:
        return None
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if not found:
        return None
    verdict = _verdict(found[0])
    return verdict[0] if verdict else None


def readonly_table() -> dict[str, tuple[str, str]]:
    """Every session id of this device that is read-only → ``(reason, holder)``.

    Batch twin of :func:`readonly_reason` + :func:`holder_name`: ONE pass over the
    project indexes instead of a full ``_find_meta`` scan per session. The session
    list used to call it per row (10k sessions × a deep copy of 10k index rows),
    which is what made ``/api/sessions`` quadratic. Same verdicts: the per-session
    functions and this table share :func:`_verdict`.
    """
    from ..session_meta import _session_meta_list

    out: dict[str, tuple[str, str]] = {}
    for slug in project_slugs():
        for m in _session_meta_list(slug):
            verdict = _verdict(m)
            if verdict:
                out[str(m.get("id"))] = verdict
    return out


def _verdict(meta: dict | None) -> tuple[str, str] | None:
    """``(reason, holder)`` for one index row, or None when it is writable."""
    if not meta or not meta.get("id"):
        return None
    if is_readonly_meta(meta):
        return ("sync_readonly", "")
    a = authority_of(meta)
    if a and a.get("writable") is False:
        return ("sync_handoff", str(a.get("holder") or ""))
    return None
