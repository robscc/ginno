"""记忆 P0/P1 共享契约守卫（docs/memory-p1/contract.md）。

钉住三件事，任一漂移即红，提醒同步更新契约文档：
1. Python 枚举字面量唯一、与文档列出的集合一致；
2. 前端 apps/web/src/lib/api/memoryP1.ts 的枚举与 Python 逐字对应；
3. 现有原生机制（scope 属性、自动保存双开关、手动提炼下限）没有被 P1 改掉。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ginno_runtime.memory import p1_contract as c

_REPO_ROOT = Path(__file__).resolve().parents[4]
_TS = _REPO_ROOT / "apps/web/src/lib/api/memoryP1.ts"
_DOC = _REPO_ROOT / "docs/memory-p1/contract.md"


def _ts_union(name: str) -> list[str]:
    text = _TS.read_text(encoding="utf-8")
    match = re.search(rf"export type {name} =\s*([^;]+);", text)
    assert match, f"memoryP1.ts 缺少类型 {name}"
    return re.findall(r'"([a-z_-]+)"', match.group(1))


def _ts_const(name: str) -> list[str]:
    text = _TS.read_text(encoding="utf-8")
    match = re.search(rf"export const {name}[^=]*=\s*\[([^]]*)\]", text)
    assert match, f"memoryP1.ts 缺少常量 {name}"
    return re.findall(r'"([a-z_-]+)"', match.group(1))


@pytest.mark.parametrize("name", ["FACT_KINDS", "FACT_STATES", "PROPOSAL_KINDS", "PROPOSAL_ACTIONS", "TRIGGERS",
                                  "INEFFECTIVE_REASONS", "CHANGE_ACTIONS"])
def test_enums_unique(name: str) -> None:
    values = getattr(c, name)
    assert len(values) == len(set(values)), f"{name} 有重复值"


def test_ts_enums_match_python() -> None:
    assert _ts_union("FactKind") == list(c.FACT_KINDS)
    assert _ts_union("FactState") == list(c.FACT_STATES)
    assert _ts_union("ProposalKind") == list(c.PROPOSAL_KINDS)
    assert _ts_union("ProposalAction") == list(c.PROPOSAL_ACTIONS)
    assert _ts_union("DistillTrigger") == list(c.TRIGGERS)
    assert _ts_union("ChangeAction") == list(c.CHANGE_ACTIONS)
    assert _ts_union("CaptureMode") == list(c.CAPTURE_MODES)
    assert sorted(_ts_union("CaptureBlocker")) == sorted(c.CAPTURE_BLOCKERS)  # "" 不被正则捕获，两边都只剩非空值
    assert "archive" in c.TRIGGERS  # 会话归档触发；archive_after_days 是条目保管，不是触发
    # 自动保存只属于自动触发：手动触发（chat / history / pool）永不直写条目
    assert _ts_union("DistillTrigger")[-1] == c.TRIGGER_AUTOMATIC == c.TRIGGERS[-1] and c.TRIGGER_AUTOMATIC in c.AUTO_SAVE_TRIGGERS
    assert not (set(c.AUTO_SAVE_TRIGGERS) & {"chat", "history", "pool"})
    assert c.CHANGE_ACTIONS[-2:] == ("auto_saved", "undo_auto_saved") and "auto_undone" not in c.CHANGE_ACTIONS
    ts_reasons = _ts_union("IneffectiveReason")
    assert sorted(ts_reasons) == sorted(c.INEFFECTIVE_REASONS)
    assert sorted(_ts_const("INEFFECTIVE_REASONS")) == sorted(c.INEFFECTIVE_REASONS)


def test_error_codes_match_python_and_doc() -> None:
    text = _TS.read_text(encoding="utf-8")
    match = re.search(r"export type MemoryP1ErrorCode =\s*([^;]+);", text)
    assert match
    ts_codes = re.findall(r'"([a-z_-]+)"', match.group(1))
    doc = _DOC.read_text(encoding="utf-8")
    missing = [code for code in ts_codes if f"| `{code}` |" not in doc]
    assert not missing, f"文档 §4 错误码表缺：{missing}"
    # 既有端点沿用的错误码必须原样保留
    for legacy in ("agent_not_found", "entry_not_found", "invalid_if_match", "revision_conflict", "memory_changed"):
        assert legacy in ts_codes
    assert c.memory_p1_contract()["version"] == c.CONTRACT_VERSION == 1


def test_doc_mentions_every_route_and_function() -> None:
    doc = _DOC.read_text(encoding="utf-8")
    for route in ("/memory/capture", "/memory/status", "/memory/proposals", "/memory/changes",
                  "/memory/history/sessions", "/memory/distill", "/memory/config", "/memory/hindsight/import",
                  "/memories/{entry_id}/sources", "/memory/changes/{change_id}/undo"):
        assert route in doc, f"文档缺路由 {route}"
    for fn in ("propose_facts", "review_proposal", "apply_capture", "ineffective_entry_ids", "fact_status", "own_sessions", "session_turns",
               "resolve_turn_source", "idle_state", "maybe_idle_distill", "effective_policy", "maybe_archive_distill",
               "record_change", "set_fact_state", "set_p1_config", "import_hindsight",
               "undo_auto_change", "automate_turns", "auto_save_permission", "allow_automatic_input"):
        assert fn in doc, f"文档缺函数 {fn}"
    for fn in ("captureFromMessage", "getFactStatus", "distillHistory", "reviewProposal", "locateSource", "undoAutoSaved"):
        assert fn in doc, f"文档缺前端函数 {fn}"
    for const in ("CHANGE_AUTO_SAVED", "CHANGE_UNDO_AUTO_SAVED", "TRIGGER_AUTOMATIC", "AUTO_SAVE_TRIGGERS",
                  "BLOCK_GLOBAL_AUTO_OFF"):
        assert const in doc, f"文档缺常量 {const}"


def test_auto_save_contract() -> None:
    """全自动记忆（2026-12-19）：枚举两端一致，原生保证仍在。"""
    assert c.CHANGE_ACTIONS[-2:] == (c.CHANGE_AUTO_SAVED, c.CHANGE_UNDO_AUTO_SAVED)
    assert c.TRIGGERS[-1] == c.TRIGGER_AUTOMATIC == "automatic"
    assert c.AUTO_TRIGGERS == (c.TRIGGER_IDLE, c.TRIGGER_ARCHIVE)     # pool 是手动提炼
    assert c.memory_p1_contract()["auto_triggers"] == [c.TRIGGER_IDLE, c.TRIGGER_ARCHIVE]
    ts = _TS.read_text(encoding="utf-8")
    assert 'auto_triggers: DistillTrigger[]' in ts
    assert 'export function undoAutoSaved(' in ts
    for field in ("saved_count", "pending_count", "run_id", "entry_ids", "undo_of"):
        assert field in ts, f"ChangeRecord 缺字段 {field}"
    assert 0 < c.AUTO_SAVE_MIN_CONFIDENCE <= 1 and c.AUTO_SAVE_MIN_CONFIDENCE > c.EXTRACT_MIN_CONFIDENCE
    assert c.BLOCK_GLOBAL_AUTO_OFF in c.CAPTURE_BLOCKERS and c.BLOCK_GLOBAL_AUTO_OFF not in c.CAPTURE_OFF_BLOCKERS
    assert c.memory_p1_contract()["capture_blockers"] == list(c.CAPTURE_BLOCKERS)
    assert '"undo_auto_saved"' in ts and '"auto_undone"' not in ts   # 撤销动作枚举两端只有一个名字
    assert '"global_auto_off"' in ts
    # 全自动复用既有双开关，没有新增策略键
    from ginno_runtime.agents.registry import DEFAULT_MEMORY_POLICY, LEGACY_MEMORY_POLICY

    assert (DEFAULT_MEMORY_POLICY["capture"], DEFAULT_MEMORY_POLICY["write_target"]) == ("auto-save", "agent")
    assert (LEGACY_MEMORY_POLICY["capture"], LEGACY_MEMORY_POLICY["write_target"]) == ("auto", "review")
    assert set(DEFAULT_MEMORY_POLICY) == set(LEGACY_MEMORY_POLICY)


def test_native_guarantees_kept() -> None:
    """P1 建在原生机制之上：这些属性是契约引用的锚点，改名即红。"""
    from ginno_runtime.memory import agent_drafts, scope, store

    assert agent_drafts.MIN_DRAFT_SAMPLES == c.MIN_AUTO_SAMPLES == 3  # 手动单条不受限，自动仍满 3
    assert callable(scope.resolve_scope)
    assert {"read_private", "capture", "passive_capture", "direct_save", "auto_save", "hindsight_write", "is_team"} <= {
        name for name in dir(scope.MemoryScope) if isinstance(getattr(scope.MemoryScope, name), property)}
    assert callable(store.agent_store) and callable(store.MemoryStore.delete)  # 删除走墓碑
    assert c.DEFAULT_P1_CONFIG["idle_distill"] is False
    assert c.DEFAULT_P1_CONFIG["archive_after_days"] == 0
