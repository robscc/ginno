"""Short-lived, immutable read receipts. Only summaries enter graph state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..code_mode.contract import MAX_RESULT

TTL = 300
CAPACITY = 128
_ID = re.compile("[0-9a-f]{32}")
_REF = re.compile(r" *\[(ref_[0-9]+)\] ")
TOOLS = ("browser_read_page", "bg_logs")
NARROW = "[error] Incomplete snapshot. Narrow ref_id/depth or tail and retry with snapshot=true."


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class Receipt:
    mode: str
    snapshot_id: str
    base: str | None
    full_bytes: int
    sent_bytes: int
    reason: str | None = None


@dataclass(frozen=True, repr=False)
class Entry:
    expires: float
    session: str
    tool: str
    scope: bytes
    body: str
    full: str
    wire: str
    receipt: Receipt
    cursor: tuple | None


_cache: OrderedDict[str, Entry] = OrderedDict()
_lock = threading.Lock()
_timer = None
slots = threading.BoundedSemaphore(8)


def _expire():
    global _timer
    with _lock:
        _timer = None
        _prune()
        _schedule()


def _prune():
    now = time.monotonic()
    while _cache and next(iter(_cache.values())).expires <= now:
        _cache.popitem(last=False)


def _schedule():
    global _timer
    if _timer is None and _cache:
        delay = next(iter(_cache.values())).expires - time.monotonic()
        _timer = threading.Timer(max(0, delay), _expire)
        _timer.daemon = True
        _timer.start()


def forget_page(session, tab):
    with _lock:
        for key, entry in list(_cache.items()):
            if entry.tool == 'browser_read_page' and entry.session == session and entry.cursor == (tab,):
                del _cache[key]


def _lookup(key, session, tool):
    if not isinstance(key, str) or not _ID.fullmatch(key):
        return None
    with _lock:
        _prune()
        item = _cache.get(key)
        if item and item.session == session and item.tool == tool:
            return item


def _rows(tree):
    rows = {}
    for line in tree.split("\n") if tree else ():
        match = _REF.match(line)
        if not match or match[1] in rows:
            raise ValueError("invalid tree")
        rows[match[1]] = line
    return rows


def _dom_patch(old, rows):
    # Apply removals first. Then fix the prefix left to right. Each anchor
    # is already in its final position, including newly inserted anchors.
    previous = _rows(old)
    ops = [["-", ref] for ref in previous if ref not in rows]
    before = None
    remaining = OrderedDict.fromkeys(ref for ref in previous if ref in rows)
    for ref, line in rows.items():
        if ref not in previous:
            ops.append(["+", ref, before, line])
        else:
            if next(iter(remaining)) != ref:
                ops.append([">", ref, before])
            remaining.pop(ref)
            if previous[ref] != line:
                ops.append(["~", ref, line])
        before = ref
    return ops


def _log_patch(old, new, full):
    if full:
        old = old.partition("\n")[2]
        header, _, new = new.partition("\n")
    # Longest suffix/prefix overlap in linear time, even on repeated lines.
    a, b = old.split("\n"), new.split("\n")
    seq = b + [None] + a
    prefix = [0] * len(seq)
    for i in range(1, len(seq)):
        n = prefix[i - 1]
        while n and seq[i] != seq[n]:
            n = prefix[n - 1]
        prefix[i] = n + (seq[i] == seq[n])
    overlap = prefix[-1]
    if not overlap:
        return None
    patch = {"drop": len(a) - overlap, "append": b[overlap:]}
    if full:
        patch["header"] = header
    return patch


def _reply(session, tool, scope, body, since, cursor=None, continuous=True, has_header=False):
    if not session or len(body) > MAX_RESULT:
        return NARROW, None
    key = secrets.token_hex(16)
    scope = hashlib.sha256(_json(scope).encode()).digest()
    old = _lookup(since, session, tool)
    mode = "reset" if since is not None else "full"
    full = _json(dict(mode=mode, snapshot_id=key, text=body))
    size = len(full.encode())
    if size > MAX_RESULT:
        return NARROW, None
    rows = _rows(body) if tool == "browser_read_page" else None
    wire, base = full, None
    reason = None
    if since is not None:
        reason = "baseline" if not old else "scope" if old.scope != scope else "continuity"
    if old and old.scope == scope and continuous:
        patch = (
            _dom_patch(old.body, rows)
            if rows is not None
            else _log_patch(old.body, body, has_header)
        )
        if patch is not None:
            reason = "size"
            candidate = _json(dict(mode="delta", snapshot_id=key, base=since, patch=patch))
            # Compare with an explicit fresh read, including the JSON envelope.
            fresh_size = len(_json(dict(mode="full", snapshot_id=key, text=body)).encode())
            if len(candidate.encode()) < fresh_size:
                wire, base, mode, size = candidate, since, "delta", fresh_size
    receipt = Receipt(mode, key, base, size, len(wire.encode()), reason if mode == "reset" else None)
    with _lock:
        _prune()
        if len(_cache) >= CAPACITY:
            _cache.popitem(last=False)
        _cache[key] = Entry(
            time.monotonic() + TTL, session, tool, scope, body, full, wire, receipt, cursor
        )
        _schedule()
    return wire, receipt


def page(session, args, result, since):
    if not isinstance(result, Page) or result.truncated is not False:
        return NARROW, None
    try:
        return _reply(session, "browser_read_page", [args, result.identity], result.text, since, cursor=(args.get("tabId"),))
    except (ValueError, TypeError):
        return NARROW, None


@dataclass(frozen=True, repr=False)
class Page:
    text: str
    identity: tuple
    truncated: bool


def logs(session, task_id, record, path: Path, tail, full, since):
    if not session or record.get("origin_session") != session:
        return "[error] Snapshots require the originating session.", None
    if not slots.acquire(False):
        return "[error] Snapshot busy. Retry later.", None
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            size = stat.st_size
            start = max(0, size - 256 * 1024)
            if full and (record.get("truncated") or size > MAX_RESULT):
                return NARROW, None
            stream.seek(start)
            data = stream.read(size - start)
            if (
                len(data) != size - start
                or stat.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns
            ):
                return NARROW, None
        if full and data.startswith(b"[... log truncated (head dropped) ...]"):
            return NARROW, None
        lines = data.decode("utf8", "replace").splitlines()
        tail = max(1, tail)
        if (start and len(lines) <= tail) or (full and len(lines) > 400):
            return NARROW, None
        if full:
            header = f"[{task_id} {record.get('status')} · {len(lines)}/{len(lines)} lines]"
            body = header + "\n" + ("\n".join(lines) if lines else "(no output)")
        else:
            body = "\n".join(lines[-tail:]) if lines else "(no output yet)"
        # Check continuity independently of line overlap (rotation, rewrite,
        # partial last line). Never fetch data outside the existing tail window.
        old = _lookup(since, session, "bg_logs")
        continuous = False
        if old and old.cursor:
            end, length, digest = old.cursor
            if start <= end - length and end <= size:
                continuous = (
                    hashlib.sha256(data[end - length - start : end - start]).digest() == digest
                )
        suffix = data[-MAX_RESULT:]
        cursor = size, len(suffix), hashlib.sha256(suffix).digest()
        scope = [
            task_id,
            record.get("started_at"),
            stat.st_dev,
            stat.st_ino,
            tail,
            full,
            record.get("truncated"),
        ]
        return _reply(session, "bg_logs", scope, body, since, cursor, continuous, has_header=full)
    except (OSError, ValueError, TypeError):
        return NARROW, None
    finally:
        slots.release()


def summary(message):
    artifact = getattr(message, "artifact", None)
    if getattr(message, "name", None) not in TOOLS or not isinstance(artifact, dict):
        return {}
    data = artifact.get("ginno_snapshot")
    if not isinstance(data, dict) or data.keys() | {"reason"} != Receipt.__annotations__.keys():
        return {}
    receipt = Receipt(**data)
    if receipt.reason is not None and (
        receipt.mode != "reset" or receipt.reason not in ("baseline", "scope", "continuity", "size", "history")
    ):
        return {}
    if receipt.mode not in ("full", "reset", "delta"):
        return {}
    if not isinstance(receipt.snapshot_id, str) or not _ID.fullmatch(receipt.snapshot_id):
        return {}
    if receipt.mode == "delta":
        if not isinstance(receipt.base, str) or not _ID.fullmatch(receipt.base):
            return {}
    elif receipt.base is not None:
        return {}
    if not all(
        type(n) is int and 0 < n <= MAX_RESULT for n in (receipt.full_bytes, receipt.sent_bytes)
    ):
        return {}
    if receipt.sent_bytes > receipt.full_bytes or (receipt.mode == "delta") != (
        receipt.sent_bytes < receipt.full_bytes
    ):
        return {}
    return asdict(receipt)


def _marker(receipt):
    return f"[{receipt.mode} snapshot {receipt.snapshot_id}; body omitted from history, retry snapshot=true]"


def for_model(history, session):
    """Hydrate copies only. Eviction/compaction cannot strand a delta."""
    seen = set()
    result = []
    for message in history:
        data = summary(message)
        if data and (entry := _lookup(data["snapshot_id"], session, message.name)):
            if data == asdict(entry.receipt) and message.content == _marker(entry.receipt):
                content = entry.wire if data["base"] in seen else entry.full
                message = message.model_copy(update={"content": content})
                seen.add(data["snapshot_id"])
        result.append(message)
    return result


def persist(message, session, max_chars, history):
    receipt = message.artifact
    entry = _lookup(receipt.snapshot_id, session, message.name)
    if (
        not entry
        or entry.receipt != receipt
        or message.content != entry.wire
        or (0 < max_chars < len(entry.full))
    ):
        return NARROW, None
    baseline = _lookup(receipt.base, session, message.name)
    if receipt.base and (
        not baseline
        or not any(
            summary(m) == asdict(baseline.receipt) and m.content == _marker(baseline.receipt)
            for m in history
        )
    ):
        # The tool may have been given an ID from a compacted-away message.
        size = len(entry.full.encode())
        receipt = Receipt("reset", receipt.snapshot_id, None, size, size, "history")
        with _lock:
            if _cache.get(receipt.snapshot_id) is not entry:
                return NARROW, None
            _cache[receipt.snapshot_id] = replace(entry, receipt=receipt, wire=entry.full)
    return _marker(receipt), asdict(receipt)
