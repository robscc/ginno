"""Memory distillation —— 草稿队列的存储与读取投影（``~/.ginno/memory/drafts/``）。

从 ``summarize.py`` 拆出：一份草稿 = 一对文件（``<id>.md`` + ``<id>.json``）的读写、
生命周期（pending → applied / discarded / expired）、蒸馏运行日志（``memory/runs.jsonl``），
以及草稿的对外投影（``draft_payload`` / ``draft_summary``）。

模型调用与提炼（``create_draft`` / ``create_forget_draft`` / ``apply_draft`` …）仍在 ``summarize``。
"""

from __future__ import annotations

import difflib
import os
import time
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths


# ---------------------------------------------------------------------------
# Draft queue (one file pair per run, single pending at a time)
# ---------------------------------------------------------------------------

PENDING = "pending"
APPLIED = "applied"
DISCARDED = "discarded"
EXPIRED = "expired"


def _atomic_write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _drafts_dir():
    d = paths.memory_drafts_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _draft_paths(draft_id: str):
    d = _drafts_dir()
    return d / f"{draft_id}.md", d / f"{draft_id}.json"


def _save_meta(draft_id: str, meta: dict[str, Any]) -> None:
    _md, meta_path = _draft_paths(draft_id)
    _atomic_write(meta_path, json.dumps(meta, ensure_ascii=False))


def _load_meta(draft_id: str) -> dict[str, Any] | None:
    _md, meta_path = _draft_paths(draft_id)
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict):
        return None
    meta.setdefault("id", draft_id)
    return meta


def _draft_ids() -> list[str]:
    """Draft ids, newest first (file names start with the creation timestamp)."""
    d = paths.memory_drafts_dir()
    if not d.exists():
        return []
    ids = [p.stem for p in d.glob("*.json") if p.is_file()]
    return sorted(ids, reverse=True)


# ---- legacy single-slot migration ------------------------------------------

_MIGRATED = False


def migrate_legacy_draft() -> str | None:
    """Move ``memory/draft.md`` + ``draft.json`` into the queue (once).

    Old builds (and any binary still in a user's app bundle) wrote the single
    slot; folding it in keeps a pending review across the upgrade instead of
    silently losing it or leaving the old path to confuse ``has_draft``.
    """
    md = paths.memory_draft_path()
    if not md.exists():
        # A stale meta without the body is meaningless — drop it.
        paths.memory_draft_meta_path().unlink(missing_ok=True)
        return None
    try:
        text = md.read_text(encoding="utf-8")
        try:
            old = json.loads(paths.memory_draft_meta_path().read_text() or "{}")
        except (OSError, json.JSONDecodeError):
            old = {}
        created = float(old.get("created_at") or md.stat().st_mtime)
        draft_id = f"{int(created)}-legacy"
        meta = {
            **old,
            "id": draft_id,
            "created_at": created,
            "status": PENDING,
            "chars": len(text),
            "trigger": old.get("trigger") or "manual",
        }
        _atomic_write(_draft_paths(draft_id)[0], text)
        _save_meta(draft_id, meta)
        md.unlink(missing_ok=True)
        paths.memory_draft_meta_path().unlink(missing_ok=True)
        return draft_id
    except OSError:
        return None


def _ensure_layout() -> None:
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    try:
        migrate_legacy_draft()
    except Exception:  # noqa: BLE001 — a broken legacy slot must never break memory
        pass


# ---- reads -----------------------------------------------------------------


def list_drafts(status: str | None = None, limit: int = 0) -> list[dict[str, Any]]:
    """Draft metadata rows, newest first. ``status`` filters by lifecycle."""
    _ensure_layout()
    rows: list[dict[str, Any]] = []
    for did in _draft_ids():
        meta = _load_meta(did)
        if not meta:
            continue
        if status and meta.get("status") != status:
            continue
        rows.append(meta)
        if limit and len(rows) >= limit:
            break
    return rows


def pending_drafts() -> list[dict[str, Any]]:
    return list_drafts(status=PENDING)


def has_draft() -> bool:
    return bool(pending_drafts())


def _latest_pending_id() -> str | None:
    rows = pending_drafts()
    return rows[0]["id"] if rows else None


def _read_draft_text(draft_id: str) -> str | None:
    md, _meta = _draft_paths(draft_id)
    try:
        return md.read_text(encoding="utf-8")
    except OSError:
        return None


def read_draft(draft_id: str | None = None) -> dict[str, Any] | None:
    """Return ``{id, draft, previous, diff, meta}`` or None when nothing pending."""
    _ensure_layout()
    did = draft_id or _latest_pending_id()
    if not did:
        return None
    meta = _load_meta(did)
    draft = _read_draft_text(did)
    if not meta or draft is None:
        return None
    previous = str(meta.get("previous") or "")
    diff = "\n".join(
        difflib.unified_diff(
            previous.splitlines(),
            draft.splitlines(),
            fromfile="MEMORY.md（当前）",
            tofile="MEMORY.md（草稿）",
            lineterm="",
        )
    )
    return {"id": did, "draft": draft, "previous": previous, "diff": diff, "meta": meta}


def _live_budget() -> int:
    """Current configured draft budget. Pending drafts are judged by THIS, not
    the budget frozen into their meta at creation — a config change must
    re-label the queue immediately (and apply_draft's interception line moves
    with it), instead of every pending row staying stale until the next run."""
    try:
        from ..knowledge.config import load_knowledge_config

        return int(load_knowledge_config().memory_budget_chars or 3000)
    except Exception:  # noqa: BLE001
        return 3000


def draft_payload(draft_id: str | None = None) -> dict[str, Any]:
    """Draft review payload shared by the list/detail endpoints and create/reuse."""
    d = read_draft(draft_id)
    if not d:
        return {"draft": None}
    meta = d["meta"]
    pending = meta.get("status", PENDING) == PENDING
    budget = _live_budget() if pending else int(meta.get("budget") or 3000)
    chars = len(d["draft"])
    return {
        "id": d["id"],
        "draft": d["draft"],
        "previous": d["previous"],
        "diff": d["diff"],
        "pool_entries": meta.get("pool_entries", 0),
        "pool_cutoff": meta.get("pool_cutoff"),
        "created_at": meta.get("created_at"),
        "trigger": meta.get("trigger", "manual"),
        "operation": meta.get("operation"),
        "model": meta.get("model") or "",
        "provider": meta.get("provider") or "",
        "status": meta.get("status", PENDING),
        "budget": budget,
        "chars": chars,
        "over_budget": chars > budget,
    }


def draft_summary(meta: dict[str, Any]) -> dict[str, Any]:
    """List-row projection (no draft body / diff)."""
    # Pending rows follow the live config budget; resolved rows keep the budget
    # frozen at creation — it is the historical fact of what they were judged by.
    pending = meta.get("status", PENDING) == PENDING
    budget = _live_budget() if pending else int(meta.get("budget") or 3000)
    chars = int(meta.get("chars") or 0)
    return {
        "id": meta.get("id"),
        "created_at": meta.get("created_at"),
        "resolved_at": meta.get("resolved_at"),
        "trigger": meta.get("trigger", "manual"),
        "operation": meta.get("operation"),
        "provider": meta.get("provider") or "",
        "model": meta.get("model") or "",
        "pool_entries": meta.get("pool_entries", 0),
        "budget": budget,
        "chars": chars,
        "over_budget": chars > budget,
        "status": meta.get("status", PENDING),
        "expired_reason": meta.get("expired_reason"),
    }


# ---- run log ---------------------------------------------------------------


def record_run(**fields: Any) -> None:
    """Append one distillation-run line. Never raises (telemetry)."""
    try:
        entry = {"ts": time.time(), **fields}
        p = paths.memory_runs_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def run_history(limit: int = 50) -> list[dict[str, Any]]:
    """Newest-first run rows (bounded read: only the tail is parsed)."""
    p = paths.memory_runs_path()
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-max(limit, 1) * 2 :]
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    # Appends are chronological in production, but a hand-edited/imported log
    # must not make "上次蒸馏" show an older row — order by timestamp.
    rows.sort(key=lambda r: float(r.get("ts") or 0), reverse=True)
    return rows[:limit] if limit > 0 else rows


def trim_runs(days: int = 90) -> int:
    """Drop run rows older than ``days`` (called at startup). Returns removed."""
    p = paths.memory_runs_path()
    if not p.exists():
        return 0
    cutoff = time.time() - days * 86400
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    kept, removed = [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            ts = float(json.loads(line).get("ts") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if ts >= cutoff:
            kept.append(line)
        else:
            removed += 1
    if removed:
        _atomic_write(p, "\n".join(kept) + ("\n" if kept else ""))
    return removed


# ---- lifecycle ---------------------------------------------------------------


def _resolve(draft_id: str, status: str, reason: str | None = None) -> bool:
    meta = _load_meta(draft_id)
    if not meta or meta.get("status") != PENDING:
        return False
    meta["status"] = status
    meta["resolved_at"] = time.time()
    if reason:
        meta["expired_reason"] = reason
    _save_meta(draft_id, meta)
    return True


def expire_stale_drafts(ttl_days: int | None = None, max_pending: int | None = None) -> list[str]:
    """Expire pending drafts past their TTL (and beyond the pending cap).

    This is the guard that makes the 2026-10-01 stall impossible: a draft
    nobody reviews stops blocking the pipeline instead of freezing it forever.
    Returns the expired ids.

    ``ttl_days = 0`` disables the TTL; ``max_pending = 0`` disables the cap.
    """
    _ensure_layout()
    from ..knowledge.config import load_knowledge_config

    cfg = load_knowledge_config()
    ttl = int(cfg.draft_ttl_days if ttl_days is None else ttl_days)
    cap = int(cfg.draft_max_pending if max_pending is None else max_pending)
    now = time.time()
    expired: list[str] = []

    def _expire(meta: dict[str, Any], reason: str) -> None:
        did = meta["id"]
        if _resolve(did, EXPIRED, reason):
            expired.append(did)
            record_run(
                run_id=f"r-{int(now)}",
                trigger=meta.get("trigger") or "auto",
                status="skipped",
                reason=reason,
                draft_id=did,
                pool_entries=meta.get("pool_entries", 0),
                chars=meta.get("chars", 0),
            )

    for meta in pending_drafts():
        created = float(meta.get("created_at") or 0)
        if ttl > 0 and created and now - created > ttl * 86400:
            _expire(meta, "expired_ttl")

    remaining = pending_drafts()  # newest first
    if cap > 0 and len(remaining) > cap:
        for meta in remaining[cap:]:
            _expire(meta, "evicted_capacity")

    _trim_draft_files()
    try:
        from .status import record_snapshot

        record_snapshot()
    except Exception:  # noqa: BLE001 — a snapshot is cosmetic
        pass
    return expired


def _trim_draft_files() -> None:
    """Keep only the newest ``draft_keep`` drafts on disk (resolved ones go first)."""
    from ..knowledge.config import load_knowledge_config

    keep = int(load_knowledge_config().draft_keep or 0)
    if keep <= 0:
        return
    rows = list_drafts()  # newest first, includes resolved
    if len(rows) <= keep:
        return
    for meta in rows[keep:]:
        if meta.get("status") == PENDING:  # never drop an unreviewed draft here
            continue
        for p in _draft_paths(str(meta["id"])):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
