"""智能体私有记忆 P1 —— core 组的侧车存储层（持久化 / 查询 / 变更记录 / 配置）。

从 ``p1_core.py`` 拆出：``agents/<id>/.memory/p1/`` 下的 entries / proposals / runs 侧车、
``changes.jsonl`` 变更记录、``p1-config.json`` 配置，以及 ``MemoryFact`` / ``Proposal`` /
``ChangeRecord`` 的查询入口。

``p1_core.<名字>`` 上的 monkeypatch（``_load_entries`` / ``write_json`` / ``_append_changes`` /
``_load_p1_auto`` …）要保持生效，所以本模块对这些名字一律经 ``_p1c`` 取用。
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from . import p1_contract as C
from . import p1_core as _p1c
from .p1_core_base import ChangeRecord, MemoryFact, Proposal, SourceRef, _dedupe_key
from .pool import sanitize_for_memory
from .store import MemoryEntry, MemoryStore, _lock, agent_store


_log = logging.getLogger("ginno.memory.p1_core")

# --------------------------------------------------------------------------- #
# 侧车持久化（agents/<id>/.memory/p1/）
# --------------------------------------------------------------------------- #
def _p1_dir(store: MemoryStore) -> Path:
    return store.work_dir / "p1"


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "null")
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _load_entries(store: MemoryStore) -> dict[str, dict[str, Any]]:
    data = _read_json(_p1_dir(store) / "entries.json", {})
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _load_proposals(store: MemoryStore) -> dict[str, dict[str, Any]]:
    data = _read_json(_p1_dir(store) / "proposals.json", {})
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _load_runs(store: MemoryStore) -> dict[str, dict[str, Any]]:
    data = _read_json(_p1_dir(store) / "runs.json", {})
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _save_json(store: MemoryStore, name: str, data: Any) -> None:
    path = _p1_dir(store) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    _p1c.write_json(path, data)


def fact_of(store: MemoryStore, entry: MemoryEntry, records: dict | None = None) -> MemoryFact:
    """条目 + 侧车记录合并成对外形状。``records`` 传入已批量加载的侧车表可避免逐条重读（N+1）。"""
    rec = (_p1c._load_entries(store) if records is None else records).get(entry.id) or {}
    legacy = bool(entry.legacy)
    state = str(rec.get("state") or C.FACT_STATE_EFFECTIVE)
    if legacy and state == C.FACT_STATE_EFFECTIVE:
        state = C.FACT_STATE_EFFECTIVE
    reason = str(rec.get("reason") or "")
    if legacy and not reason:
        reason = C.REASON_LEGACY
    return MemoryFact(
        id=entry.id,
        text=entry.text,
        revision=entry.revision,
        created=entry.created,
        updated=entry.updated,
        source_session=entry.source_session,
        turn_id=entry.turn_id,
        actor=entry.actor,
        pinned=entry.pinned,
        summary=entry.summary,
        legacy=legacy,
        kind=str(rec.get("kind") or C.FACT_KIND_FACT),
        state=state,
        dedupe_key=str(rec.get("dedupe_key") or _dedupe_key(entry.text)),
        sources=[SourceRef.from_dict(s).to_dict() for s in (rec.get("sources") or [])],
        reason=reason,
        reason_ref=rec.get("reason_ref") if isinstance(rec.get("reason_ref"), str) else None,
        archived_at=rec.get("archived_at")
        if isinstance(rec.get("archived_at"), (int, float))
        else None,
        last_used=rec.get("last_used") if isinstance(rec.get("last_used"), (int, float)) else None,
    )


def gc_sidecars(store: MemoryStore) -> list[str]:
    """惰性 GC：丢掉指向墓碑条目的侧车记录，返回被清除的 entry_id。"""
    dead = set(store.tombstones())
    with _lock(f"p1:{store.key}"):
        records = _p1c._load_entries(store)
        gone = [eid for eid in records if eid in dead]
        if not gone:
            return []
        for eid in gone:
            records.pop(eid, None)
        _save_json(store, "entries.json", records)
        return gone


def list_facts(agent_id: str) -> list[MemoryFact]:
    store = agent_store(agent_id)
    records = _p1c._load_entries(store)  # 侧车状态一次读入，逐条 fact_of 复用（不逐条重读文件）
    facts = [fact_of(store, e, records) for e in store.entries()]
    gc_sidecars(store)
    live = {f.id for f in facts}
    return [f for f in facts if f.id in live]


def ineffective_entry_ids(agent_id: str) -> set[str]:
    """**不应生效**的条目 id：侧车 state 不是 ``effective``（archived / superseded / …）。

    生产读路径（个人注入、团队授权注入、检索）在预算与授权之前先按它排除——只让有效条目
    进提示词。侧车表一次读入；没有侧车记录的条目视为 effective（与 ``fact_of`` 同口径）。"""
    store = agent_store(agent_id)
    dead = set(store.tombstones())
    records = _p1c._load_entries(store)
    return {
        eid
        for eid, rec in records.items()
        if eid not in dead and str((rec or {}).get("state") or C.FACT_STATE_EFFECTIVE) != C.FACT_STATE_EFFECTIVE
    }


def entry_sources(agent_id: str, entry_id: str) -> list[dict[str, Any]]:
    store = agent_store(agent_id)
    if store.get(entry_id) is None:
        return []
    return fact_of(store, store.get(entry_id)).sources  # type: ignore[arg-type]


def get_proposal(agent_id: str, proposal_id: str) -> Proposal | None:
    data = _load_proposals(agent_store(agent_id)).get(str(proposal_id))
    return Proposal.from_dict(data) if data else None


def list_proposals(agent_id: str, *, status: str | None = None) -> list[Proposal]:
    items = [Proposal.from_dict(v) for v in _load_proposals(agent_store(agent_id)).values()]
    if status:
        items = [p for p in items if p.status == status]
    return sorted(items, key=lambda p: (-(p.created_at), p.id))


def _changes_path(store: MemoryStore) -> Path:
    return _p1_dir(store) / "changes.jsonl"


def list_changes(
    agent_id: str, *, limit: int = 50, before_id: str | None = None
) -> list[ChangeRecord]:
    path = _changes_path(agent_store(agent_id))
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    rows: list[ChangeRecord] = []
    for ln in lines:
        try:
            data = json.loads(ln)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id"):
            row = ChangeRecord.from_dict(data)
            if isinstance(row.entry_ids, list):
                rows.append(row)
    rows.sort(key=lambda r: (-(r.at), r.id))
    if before_id:
        idx = next((i for i, r in enumerate(rows) if r.id == before_id), None)
        if idx is not None:
            rows = rows[idx + 1 :]
    return rows[: max(0, int(limit))]


def _append_changes(store: MemoryStore, records: list[ChangeRecord]) -> None:
    path = _changes_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 追加式：读-改-写整文件原子替换（调用方已持锁）
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
    except FileNotFoundError:
        existing = ""
    line = "\n".join(json.dumps(record.to_dict(), ensure_ascii=False) for record in records)
    _p1c.write_text(
        path,
        (existing + line + "\n")
        if existing.endswith("\n") or not existing
        else existing + "\n" + line + "\n",
    )


def _new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):x}_{secrets.token_hex(5)}"


# --------------------------------------------------------------------------- #
# 变更记录
# --------------------------------------------------------------------------- #


def record_change(
    agent_id: str,
    action: str,
    *,
    entry_id: str | None = None,
    proposal_id: str | None = None,
    session_id: str | None = None,
    detail: str = "",
    request_id: str | None = None,
    trigger: str = "",
    run_id: str = "",
    entry_ids: list[str] | None = None,
    saved_count: int = 0,
    pending_count: int = 0,
    undo_of: str | None = None,
    target: str = "entry",
    before: str | list[str] | None = None,
    after: str | list[str] | None = None,
    batch: list[ChangeRecord] | None = None,
) -> str | None:
    if action not in C.CHANGE_ACTIONS:
        return None
    detail = sanitize_for_memory(str(detail or ""))[:120]
    store = agent_store(agent_id)
    with _lock(f"p1:{store.key}"):
        if request_id:
            request_target = entry_id or proposal_id or undo_of
            for row in list_changes(agent_id, limit=10_000):
                if (
                    row.request_id == request_id
                    and row.action == action
                    and (row.entry_id or row.proposal_id or row.undo_of) == request_target
                ):
                    return row.id
        rec = ChangeRecord(
            id=_new_id("chg"),
            agent_id=agent_id,
            at=time.time(),
            action=action,
            entry_id=entry_id,
            proposal_id=proposal_id,
            session_id=session_id,
            detail=detail,
            request_id=request_id,
            trigger=trigger if trigger in C.TRIGGERS else "",
            run_id=str(run_id or ""),
            entry_ids=[str(i) for i in (entry_ids or []) if i],
            saved_count=max(0, int(saved_count or 0)),
            pending_count=max(0, int(pending_count or 0)),
            undo_of=undo_of, target=target, before=before, after=after,
        )
        if batch is None:
            _p1c._append_changes(store, [rec])
        else:
            batch.append(rec)
        return rec.id


# --------------------------------------------------------------------------- #
# P1 配置
# --------------------------------------------------------------------------- #


def _config_path(store: MemoryStore) -> Path:
    return store.work_dir / "p1-config.json"


def get_p1_config(agent_id: str) -> dict:
    store = agent_store(agent_id)
    saved = _read_json(_config_path(store), {})
    cfg = dict(C.DEFAULT_P1_CONFIG)
    if isinstance(saved, dict):
        for key in cfg:
            if key in saved:
                cfg[key] = saved[key]
    cfg["auto_kinds"] = list(cfg["auto_kinds"])
    return cfg


def _validate_config(cfg: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(cfg.get("idle_distill"), bool):
        errors.append("idle_distill")
    for key, (low, high) in C.P1_CONFIG_BOUNDS.items():
        val = cfg.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or not low <= val <= high:
            errors.append(key)
    if not isinstance(cfg.get("archive_distill"), bool):
        errors.append("archive_distill")
    kinds = cfg.get("auto_kinds")
    allowed = set(C.DEFAULT_AUTO_KINDS) | {C.FACT_KIND_FACT}
    if (
        not isinstance(kinds, list)
        or not kinds
        or any(k not in allowed for k in kinds)
        or len(set(kinds)) != len(kinds)
    ):
        errors.append("auto_kinds")
    return errors


def set_p1_config(agent_id: str, patch: dict, *, expected_version: int | None = None) -> dict:
    store = agent_store(agent_id)
    if not isinstance(patch, dict):
        return {"ok": False, "code": "invalid_config", "detail": "patch must be an object"}
    with _lock(f"p1:{store.key}"):
        current = get_p1_config(agent_id)
        unknown = sorted(set(patch) - set(C.DEFAULT_P1_CONFIG))
        if unknown:
            return {
                "ok": False,
                "code": "invalid_config",
                "detail": f"unknown keys: {', '.join(unknown)}",
            }
        if expected_version is not None and expected_version != current.get("version"):
            return {
                "ok": False,
                "code": "revision_conflict",
                "current_version": current.get("version"),
            }
        merged = {**current, **{k: v for k, v in patch.items() if k != "version"}}
        errors = _validate_config(merged)
        if not errors and any(current.get(k) != v for k, v in merged.items() if k != "version"):
            merged["version"] = int(current.get("version") or 0) + 1   # 真有改动才升版本：If-Match 才有意义
        if errors:
            return {
                "ok": False,
                "code": "invalid_config",
                "detail": f"invalid values: {', '.join(errors)}",
            }
        _config_path(store).parent.mkdir(parents=True, exist_ok=True)
        _p1c.write_json(_config_path(store), merged)
    if merged.get("archive_distill") and not current.get("archive_distill"):
        # 关 → 开：先把此刻已归档的会话打上基线标记，归档触发只处理「启用之后」新归档的会话
        try:
            _p1c._load_p1_auto().snapshot_archive_baseline(agent_id)
        except Exception:  # noqa: BLE001 — 基线写不出时宁可关掉开关，也不倒扫历史
            _log.exception("p1_archive_baseline_failed agent=%s", agent_id)
            with _lock(f"p1:{store.key}"):
                _p1c.write_json(_config_path(store), {**merged, "archive_distill": False})
            return {"ok": False, "code": "invalid_config", "detail": "archive baseline could not be written"}
    return {"ok": True, "config": merged}


# --------------------------------------------------------------------------- #
# 条目 P1 侧车状态
# --------------------------------------------------------------------------- #


def _set_record(store: MemoryStore, entry_id: str, **patch: Any) -> dict[str, Any]:
    records = _p1c._load_entries(store)
    rec = records.get(entry_id) or {
        "kind": C.FACT_KIND_FACT,
        "state": C.FACT_STATE_EFFECTIVE,
        "sources": [],
    }
    rec.update(patch)
    records[entry_id] = rec
    _save_json(store, "entries.json", records)
    return rec


def _fact_exists(store: MemoryStore, entry_id: str) -> bool:
    return store.get(entry_id) is not None
