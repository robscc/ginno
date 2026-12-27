"""智能体私有记忆 P1 —— 提炼 / 提案 / 审核 / 变更记录 / 状态计数（core 组）。

契约：``docs/memory-p1/contract.md`` §2.1。设计要点：

- 条目正文的唯一权威仍是 ``MemoryStore``（``memory/<id>.md``）；本模块只在
  ``agents/<id>/.memory/p1/`` 下维护**侧车**（kind/state/dedupe_key/sources…）。
- ``propose_facts`` 是提炼的唯一入口，**只产提案**，任何情况都不直接写条目；
  conflict / correction 只能经 ``review_proposal`` 落库。
- 唯一的例外是 ``automate_turns``（自动保存）：只在「原生可信本人个人 main 会话 × 策略
  capture=auto-save × write_target=agent × 全局开关开」且候选可靠、有用户原句支持时直写
  条目；模糊冲突 / 无证据纠正 / 不可靠候选仍只进待审。每次直写记 ``auto_saved`` 变更并
  留旧版本，可经 ``undo_auto_change`` 撤销，撤销后同一事实不自动重建。
- 原始对话不当长期记忆：候选须是模型提炼出的独立陈述，正文过 sanitize，
  原文照抄、指令样文本、寒暄/无信息量内容一律丢弃。
- 全部函数不抛业务异常，失败走返回值 ``code``。

实现按职责拆在同目录的子模块里，本模块保留对外命名空间（公共符号 + 测试可 patch 的名字）：

* ``p1_core_base`` —— 形状（SourceRef / MemoryFact / Proposal / ChangeRecord）、共享运行时状态、
  文本与过滤工具；
* ``p1_core_store`` —— 侧车持久化（entries / proposals / runs / changes / p1-config）与查询；
* ``p1_core_review`` —— 条目状态、聊天「记住」落库、提案审核；
* ``p1_core_auto`` —— 自动保存（许可、直写、撤销）；
* ``p1_core_extract`` —— 过滤规则、模型抽取、``propose_facts``；
* ``p1_core_hindsight`` —— Hindsight 单次导入；
* 本模块 —— 配置与策略推导、状态计数（``fact_status``）、契约描述。

子模块里凡是被测试 monkeypatch 的名字都经 ``_p1c``（即本模块）取用，patch 语义不变。
"""

from __future__ import annotations

from typing import Any

from ..atomic_json import write_json, write_text  # noqa: F401 — 测试 monkeypatch p1_core.write_json / write_text（子模块经 _p1c 取用）
from . import p1_contract as C
from .store import MemoryStore, MemoryStoreError, _lock, agent_store  # noqa: F401 — 对外命名空间（测试用）

__all__ = [
    "MemoryFact",
    "SourceRef",
    "Proposal",
    "ChangeRecord",
    "fact_of",
    "list_facts",
    "get_proposal",
    "list_proposals",
    "list_changes",
    "propose_facts",
    "automate_turns",
    "undo_auto_change",
    "auto_save_permission",
    "review_proposal",
    "record_change",
    "set_fact_state",
    "set_p1_config",
    "get_p1_config",
    "import_hindsight",
    "fact_status",
    "entry_sources",
    "gc_sidecars",
]

# --------------------------------------------------------------------------- #
# 形状
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# 子模块：实现按职责拆到 p1_core_*.py，这里保留对外命名空间（公共符号 + 测试可 patch 的名字）
# --------------------------------------------------------------------------- #

from .p1_core_base import (  # noqa: E402,F401
    MAX_TEXT,
    ChangeRecord,
    MemoryFact,
    Proposal,
    SourceRef,
    _CJK,
    _LATIN_WORD,
    _MODEL_EXECUTOR,
    _NEG,
    _RUNNING,
    _RUNNING_LOCK,
    _SENSITIVE,
    _SMALLTALK,
    _STATUS_EXECUTOR,
    _TRANSCRIPT,
    _TRIVIAL,
    _UNTRUSTED,
    _VAL,
    _dedupe_key,
    _entry_tokens,
    _jaccard,
    _mutually_exclusive,
    _tokens,
    _trim_sources,
)
from .p1_core_store import (  # noqa: E402,F401
    _append_changes,
    _changes_path,
    _config_path,
    _fact_exists,
    _load_entries,
    _load_proposals,
    _load_runs,
    _new_id,
    _p1_dir,
    _read_json,
    _save_json,
    _set_record,
    _validate_config,
    entry_sources,
    fact_of,
    gc_sidecars,
    get_p1_config,
    get_proposal,
    ineffective_entry_ids,
    list_changes,
    list_facts,
    list_proposals,
    record_change,
    set_p1_config,
)
from .p1_core_review import (  # noqa: E402,F401
    _accept,
    _mark_superseded,
    _resolve,
    apply_capture,
    review_proposal,
    set_fact_state,
)
from .p1_core_auto import (  # noqa: E402,F401
    _AUTO_RETRY_SKIPPED,
    _AUTO_SAVED_FILE,
    _OPT_OUT,
    _auto_correct,
    _auto_finish,
    _auto_reused,
    _auto_saved_path,
    _auto_skipped,
    _forbidden,
    _forbidden_keys,
    _later_edited,
    _load_auto_saved,
    _quote_supported,
    _session_auto_allowed,
    _unique_correction_target,
    allow_automatic_input,
    auto_save_permission,
    automate_turns,
    undo_auto_change,
)
from .p1_core_extract import (  # noqa: E402,F401
    EXTRACT_PROMPT,
    _classify,
    _clean_candidate_text,
    _extract,
    _finish,
    _is_raw_transcript,
    _is_trivial,
    _reject_reason,
    _run_extraction,
    _sources_for,
    _turn_count,
    _turn_of,
    propose_facts,
)
from .p1_core_hindsight import (  # noqa: E402,F401
    _hindsight_project,
    _hindsight_read,
    _read_status,
    _run,
    hindsight_status,
    import_hindsight,
)

# --------------------------------------------------------------------------- #
# 状态计数
# --------------------------------------------------------------------------- #


def _load_p1_auto():
    from . import p1_auto

    return p1_auto


def _auto_policy(agent_id: str) -> dict:
    """采集模式与空闲状态由 auto 组推导（契约 §2.1：core 不自己推导采集模式和空闲）。

    五组合并后不再吞异常：auto 不可用就是真故障，交给调用方 / 日志，而不是悄悄回退成
    「review + disabled」——那会把「自动提炼其实坏了」显示成「一切正常只是没开」。"""
    p1_auto = _load_p1_auto()
    return {"policy": p1_auto.effective_policy(agent_id), "idle": p1_auto.idle_state(agent_id)}


def _agent_session_ids(agent_id: str, project_slug: str | None = None) -> list[str]:
    """该 agent 名下会话 id（含已归档），用于取最近一次注入清单。"""
    from .. import paths
    from ..session_meta import _session_meta_list

    root = paths.home() / "projects"
    slugs = (
        [project_slug]
        if project_slug
        else ([p.name for p in root.iterdir() if p.is_dir()] if root.exists() else [])
    )
    out: list[str] = []
    for slug in slugs:
        try:
            for meta in _session_meta_list(slug):
                if meta.get("agent_id") == agent_id and meta.get("id"):
                    out.append(str(meta["id"]))
        except Exception:  # noqa: BLE001 — 索引损坏不应拖垮状态接口
            continue
    return out


def _manifest_reasons(agent_id: str, session_id: str | None) -> dict[str, int]:
    from . import inject

    reasons: dict[str, int] = {}
    manifests: list[dict[str, Any]] = []
    if session_id:
        m = inject.last_manifest(session_id)
        if m:
            manifests.append(m)
    if not manifests:
        # 进程内清单不可得（重启 / 其它会话）：对所有会话不可得时用 compute_manifest 兜底
        for sid in _agent_session_ids(agent_id)[-20:]:
            m = inject.last_manifest(sid)
            if m:
                manifests.append(m)
    if not manifests:
        try:
            from .scope import resolve_scope

            manifests.append(inject.compute_manifest(resolve_scope("", actor_agent_id=agent_id)))
        except Exception:  # noqa: BLE001
            pass
    for m in manifests[-1:]:
        for row in m.get("skipped") or []:
            if isinstance(row, dict) and row.get("reason"):
                reasons[str(row["reason"])] = reasons.get(str(row["reason"]), 0) + 1
    return reasons


def fact_status(agent_id: str, *, session_id: str | None = None) -> dict:
    store = agent_store(agent_id)
    gc_sidecars(store)
    facts = list_facts(agent_id)
    proposals = list_proposals(agent_id)
    auto = _auto_policy(agent_id)
    policy = auto["policy"]
    idle = auto["idle"]

    counts: dict[str, Any] = {
        "effective": 0,
        "by_kind": {k: 0 for k in C.FACT_KINDS},
        "superseded": 0,
        "conflict": 0,
        "archived": 0,
        "pending_proposals": sum(1 for p in proposals if p.status == C.PROPOSAL_PENDING),
        "pool_entries": _pool_count(agent_id),
    }
    reasons: dict[str, int] = {}
    for f in facts:
        counts["by_kind"][f.kind] = counts["by_kind"].get(f.kind, 0) + 1
        if f.state == C.FACT_STATE_EFFECTIVE and not f.reason:
            counts["effective"] += 1
        elif f.state == C.FACT_STATE_SUPERSEDED:
            counts["superseded"] += 1
        elif f.state == C.FACT_STATE_CONFLICT:
            counts["conflict"] += 1
        elif f.state == C.FACT_STATE_ARCHIVED:
            counts["archived"] += 1
        if f.reason:
            reasons[f.reason] = reasons.get(f.reason, 0) + 1
    for reason, n in _manifest_reasons(agent_id, session_id).items():
        if reason in C.INEFFECTIVE_REASONS:
            reasons[reason] = reasons.get(reason, 0) + n
    # 整体原因：策略让全部条目此刻不生效 —— 各计 1 次，不按条目数重复
    if counts["effective"]:
        if policy.get("capture_mode") == C.CAPTURE_MODE_OFF and policy.get("blocker") in (
            C.BLOCK_POLICY_OFF,
            C.BLOCK_GLOBAL_OFF,
        ):
            reasons.setdefault(C.REASON_MEMORY_OFF, 1)
        pol = policy.get("policy") or {}
        if pol.get("read_private") is False:
            reasons.setdefault(C.REASON_POLICY_PRIVATE_OFF, 1)
    last_at, last_trigger = None, None
    runs = sorted(_load_runs(store).values(), key=lambda r: float(r.get("at") or 0), reverse=True)
    for r in runs:
        if not r.get("skipped") and r.get("run_id"):
            last_at, last_trigger = float(r.get("at") or 0), str(r.get("trigger") or "")
            break
    project = _hindsight_project(session_id) if session_id else None
    hind = _read_status(project)
    reason_list = [
        {"reason": r, "count": reasons[r]} for r in C.INEFFECTIVE_REASONS if r in reasons
    ]
    return {
        "ok": True,
        "agent_id": agent_id,
        "revision": store.revision,
        "counts": counts,
        "reasons": reason_list,
        "last_distilled_at": last_at,
        "last_distill_trigger": last_trigger,
        "idle": {
            k: idle.get(k)
            for k in ("enabled", "minutes", "due", "last_activity_at", "due_at", "blocked", "auto_off")
        },
        "hindsight": {
            "auto_write": False,
            "state": str(hind.get("state") or "unavailable"),
            "bank": hind.get("bank"),
        },
        "policy": policy,
        "contract": memory_p1_contract(),
    }


def _pool_count(agent_id: str) -> int:
    try:
        from .pool import read_pool

        return len(read_pool(agent_id))
    except Exception:  # noqa: BLE001
        return 0


def memory_p1_contract() -> dict[str, Any]:
    return C.memory_p1_contract()
