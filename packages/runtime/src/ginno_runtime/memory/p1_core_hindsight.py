"""智能体私有记忆 P1 —— core 组的 Hindsight 单次导入（只产待审提案）。

从 ``p1_core.py`` 拆出：``hindsight_status`` / ``_read_status`` / ``_run``（限时状态查询）、
``_hindsight_read``（recall 读取）与 ``import_hindsight``。

``p1_core.<名字>`` 上的 monkeypatch（``_run`` / ``hindsight_status`` / ``_hindsight_project`` /
``_hindsight_read`` / ``_load_entries`` …）要保持生效，所以本模块对这些名字一律经 ``_p1c`` 取用。
"""

from __future__ import annotations

import asyncio

from . import p1_contract as C
from . import p1_core as _p1c
from .p1_core_base import _MODEL_EXECUTOR, _STATUS_EXECUTOR, Proposal, _dedupe_key
from .p1_core_extract import _clean_candidate_text, _reject_reason
from .p1_core_store import _load_proposals, _new_id, _save_json, record_change
from .pool import sanitize_for_memory
from .store import _lock, agent_store


# --------------------------------------------------------------------------- #
# Hindsight 单次导入（只产待审提案）
# --------------------------------------------------------------------------- #


def _hindsight_project(session_id: str) -> str | None:
    try:
        from ..session_meta import _find_meta

        found = _find_meta(session_id)
        return str(found[1]) if found and found[1] else None
    except Exception:  # noqa: BLE001
        return None


def _hindsight_read(bank: str | None, project: str | None) -> list[str] | None:
    """在工作线程里跑独立事件循环调 Hindsight recall；None = 不可用。"""

    from . import hindsight

    async def _read() -> list[str]:
        url, target_bank = hindsight.target(project)
        if bank and bank != target_bank:
            raise ValueError("bank mismatch")
        data = await hindsight.call(
            url,
            target_bank,
            "recall",
            {"query": "user preferences decisions constraints", "max_tokens": 2048},
        )
        rows = data.get("results") if isinstance(data, dict) else None
        out: list[str] = []
        for row in rows or []:
            text = sanitize_for_memory(str(row.get("text") or "")) if isinstance(row, dict) else ""
            if text:
                out.append(text[:700])
        return out

    future = _MODEL_EXECUTOR.submit(lambda: asyncio.run(asyncio.wait_for(_read(), timeout=95)))
    try:
        return future.result(timeout=100)
    except Exception:
        future.cancel()
        return None


def _run(fn, timeout: float):
    future = _STATUS_EXECUTOR.submit(fn)
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        future.cancel()
        raise


def _read_status(project: str | None) -> dict:
    try:
        return _p1c._run(lambda: asyncio.run(asyncio.wait_for(_p1c.hindsight_status(project), timeout=3)), 4)
    except TimeoutError:
        return {"state": "unavailable"}


async def hindsight_status(project: str | None) -> dict:
    from . import hindsight

    try:
        return await hindsight.bank_status(project)
    except Exception:  # noqa: BLE001
        return {"state": "unavailable"}


def import_hindsight(
    agent_id: str,
    *,
    session_id: str,
    bank: str | None = None,
    confirm: bool = False,
    request_id: str | None = None,
) -> dict:
    if not confirm:
        return {"ok": False, "code": "confirm_required"}
    store = agent_store(agent_id)
    project = _p1c._hindsight_project(session_id)
    status = _read_status(project)
    if status.get("state") != "connected":
        return {"ok": False, "code": "hindsight_unavailable"}
    target_bank = str(status.get("bank") or bank or "")
    texts = _p1c._hindsight_read(bank, project)
    if texts is None:
        return {"ok": False, "code": "hindsight_unavailable"}
    with _lock(f"p1:{store.key}"):
        proposals = _load_proposals(store)
        records = _p1c._load_entries(store)
        known = {_dedupe_key(p.get("text", "")) for p in proposals.values()}
        known |= {
            str((records.get(e.id) or {}).get("dedupe_key") or _dedupe_key(e.text))
            for e in store.entries()
        }
        run_id = _new_id("run")
        created: list[Proposal] = []
        for text in texts:
            body = _clean_candidate_text(text)
            if not body or _reject_reason(body, []) or _dedupe_key(body) in known:
                continue
            known.add(_dedupe_key(body))
            p = Proposal(
                id=_new_id("prop"),
                agent_id=agent_id,
                kind=C.PROPOSAL_NEW,
                fact_kind=C.FACT_KIND_FACT,
                text=body,
                status=C.PROPOSAL_PENDING,
                trigger=C.TRIGGER_POOL,
                confidence=0.5,
                sources=[],
                related_entry_ids=[],
                base_revision=store.revision,
                run_id=run_id,
            )
            proposals[p.id] = p.to_dict()
            created.append(p)
            record_change(
                agent_id,
                C.CHANGE_PROPOSE,
                proposal_id=p.id,
                detail=body[:60],
                request_id=request_id,
            )
        _save_json(store, "proposals.json", proposals)
        record_change(
            agent_id,
            C.CHANGE_IMPORT_HINDSIGHT,
            session_id=session_id,
            detail=target_bank,
            request_id=request_id,
        )
    return {"ok": True, "proposals": [p.to_dict() for p in created], "bank": target_bank}
