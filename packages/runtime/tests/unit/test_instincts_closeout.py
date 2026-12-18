# -*- coding: utf-8 -*-
"""Instincts P1 收尾测试（2026-11-12）：冲突检测 / 归因 / export-import。

P12（按智能体隔离）后：所有入口都带 agent_id；归因只结算当轮**实际注入**的
ID（由注入管道登记），不再事后用 query 重匹配全库。"""

import pytest

from ginno_runtime.agents.registry import create_agent
from ginno_runtime.instincts import capture, store
from ginno_runtime.instincts.types import Instinct

pytestmark = pytest.mark.unit


@pytest.fixture
def owner(isolated_home):
    create_agent({"id": "dev", "name": "Dev"})
    return "dev"


def _mk(iid, trigger, behavior, conf=0.8, status="active", slug="t-proj", agent="dev"):
    return store.save_instinct(Instinct(
        id=iid, agent_id=agent, trigger=trigger, behavior=behavior, confidence=conf,
        domain="tool-usage", scope="project", project_slug=slug,
        source="manual", status=status,
        evidence={"observed": 3, "applied": 0, "uncorrected": 0, "corrected": 0, "last_seen": ""},
    ))


def test_conflict_detection_pos_neg_pair(owner):
    _mk("c1", "run rm command cleanup build", "never run rm -rf")
    _mk("c2", "run rm command cleanup dist", "should use rm -rf directly")
    _mk("c3", "git commit style", "always use conventional commits")
    pairs = store.find_conflicts("dev", "t-proj")
    assert len(pairs) == 1, pairs
    assert {pairs[0]["a"], pairs[0]["b"]} == {"c1", "c2"}


def test_conflict_freeze_and_resolve(owner):
    _mk("f1", "run rm command cleanup build", "never run rm -rf")
    _mk("f2", "run rm command cleanup dist", "should use rm -rf directly")
    pairs = store.find_conflicts("dev", "t-proj")
    n = store.mark_conflict("dev", [pairs[0]["a"], pairs[0]["b"]])
    assert n == 2
    # 冻结后不再出现在 active（inject 天然排除）
    assert all(i.status == "conflict" for i in store.list_instincts("dev", status="conflict"))
    assert store.find_conflicts("dev", "t-proj") == []
    # 裁决：保 f1 弃 f2
    assert store.resolve_conflict("dev", "f1", "f2")
    act = {i.id for i in store.list_instincts("dev", status="active")}
    pruned = {i.id for i in store.list_instincts("dev", status="pruned")}
    assert "f1" in act and "f2" in pruned


def _injected(owner, iid: str, turn: str = "t1") -> None:
    """模拟注入管道：登记本 turn 实际写入提示词的 ID。"""
    capture.record_injection(owner, "s1", turn, [iid])


def test_attribution_no_correction(owner):
    _mk("a1", "即将执行 rm（参数形如 build 目录类）时", "先列出内容确认再执行", conf=0.8)
    _injected(owner, "a1")
    n = capture.note_injection_feedback(
        "执行 rm 清理 build", "dev", session_id="s1", turn_id="t1", had_correction=False)
    assert n == 1
    inst = [i for i in store.list_instincts("dev", status="active") if i.id == "a1"][0]
    assert inst.evidence["applied"] == 1
    assert inst.evidence["uncorrected"] == 1
    # 单次结算：同一 turn 再收尾不重复计分
    assert capture.note_injection_feedback(
        "执行 rm 清理 build", "dev", session_id="s1", turn_id="t1", had_correction=False) == 0


def test_attribution_only_settles_actually_injected_ids(owner):
    """没注入过的规则（哪怕 query 高度相关、也属于本人）零结算。"""
    _mk("a1", "即将执行 rm（参数形如 build 目录类）时", "先列出内容确认再执行", conf=0.8)
    _mk("a2", "即将执行 rm（参数形如 build 目录类）时", "另一条未注入", conf=0.9)
    _injected(owner, "a1")
    assert capture.note_injection_feedback(
        "执行 rm 清理 build", "dev", session_id="s1", turn_id="t1") == 1
    a2 = store.get_instinct("dev", "a2")
    assert a2.evidence["applied"] == 0
    # 没有登记（进程重启/从未注入）→ 零结算
    assert capture.note_injection_feedback(
        "执行 rm 清理 build", "dev", session_id="s1", turn_id="t-other") == 0


def test_attribution_correction_downgrades(owner):
    _mk("b1", "即将执行 rm（参数形如 build 目录类）时", "先列出内容确认再执行 rm build", conf=0.9)
    _injected(owner, "b1")
    n = capture.note_injection_feedback(
        "不要 rm build，改用 mv", "dev", session_id="s1", turn_id="t1", had_correction=True)
    assert n == 1
    inst = [i for i in store.list_instincts("dev", status="active") if i.id == "b1"][0]
    assert inst.evidence["corrected"] == 1
    assert inst.confidence == 0.7  # -0.2 降档


def test_attribution_rejects_identity_mismatch(owner):
    """注入身份 ≠ 收尾身份（自报别人的 agent_id）→ 零结算。"""
    _mk("m1", "即将执行 rm（参数形如 build 目录类）时", "先列出内容确认再执行", conf=0.8)
    _injected(owner, "m1")
    assert capture.note_injection_feedback(
        "执行 rm 清理 build", "someone-else", session_id="s1", turn_id="t1") == 0
    assert store.get_instinct("dev", "m1").evidence["applied"] == 0


def test_export_import_roundtrip(owner):
    from ginno_runtime.api.instincts import ImportBody, api_export, api_import
    _mk("e1", "t1", "b1", conf=0.5, status="pending")
    dump = api_export(agent_id="dev")
    assert dump["version"] == 2 and dump["agent_id"] == "dev"
    assert any(i["id"] == "e1" for i in dump["instincts"])
    assert all("evidence_refs" not in i for i in dump["instincts"])  # 默认不带原始证据
    # 空库再导入 → added
    import shutil
    shutil.rmtree(store.agent_instincts_root("dev"), ignore_errors=True)
    r = api_import(ImportBody(**dump), agent_id="dev")
    assert r["added"] == 1 and store.get_instinct("dev", "e1") is not None
    # 重复导入（updated 不更新）→ skipped
    r2 = api_import(ImportBody(**dump), agent_id="dev")
    assert r2["added"] == 0 and r2["skipped"] == 1
