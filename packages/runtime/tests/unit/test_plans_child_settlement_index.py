"""``plans.store.child_settlement_index`` —— 子代理完成时间索引（只读）。

任务中心「已完成子代理」用它把清单条目的 ``settled_at`` 作为可信完成时间。
钉住：映射正确（无 child / 未 settle 的条目不进索引）、跨项目跨清单、
同 child 取最晚、文件签名缓存（未变不重解析、变了重解析、删除即出索引）、
坏文件静默跳过、索引函数不写盘。
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import jsonx, paths
from ginno_runtime.plans import store as plan_store

pytestmark = pytest.mark.unit

_NOW = time.time()


@pytest.fixture(autouse=True)
def _reset():
    plan_store.reset_child_settlement_index_for_tests()
    yield
    plan_store.reset_child_settlement_index_for_tests()


def _seed(session_id: str, slug: str = "default", goals: tuple[str, ...] = ("a", "b")) -> dict:
    paths.session_index_path(slug).parent.mkdir(parents=True, exist_ok=True)
    plan = plan_store.create_plan(
        session_id, slug=slug, title="t", items=[{"agent_type": "implementer", "goal": g} for g in goals]
    )
    plan_store._CACHE.clear()  # 索引只看磁盘，不受 plan 内存缓存影响
    return plan


def _settle(slug: str, session_id: str, plan_id: str, item_id: str, child: str, status: str = "done") -> float:
    plan_store.mark_running(slug, session_id, plan_id, item_id, child)
    plan_store.mark_settled(slug, session_id, plan_id, item_id, status, result_summary="ok")
    plan_store._CACHE.clear()
    return next(
        it["settled_at"] for it in plan_store.get_plan(slug, session_id, plan_id)["items"]
        if it["item_id"] == item_id
    )


def test_index_maps_settled_items_across_plans_and_projects(isolated_home):
    p1 = _seed("s-1")
    p2 = _seed("s-2", slug="other", goals=("x", "y", "z"))
    t1 = _settle("default", "s-1", p1["plan_id"], "it_1", "child-1")
    _settle("default", "s-1", p1["plan_id"], "it_2", "child-2", status="failed")
    _settle("other", "s-2", p2["plan_id"], "it_2", "child-3", status="stopped")
    # it_1 / it_3 of p2: pending，无 child → 不进索引
    plan_store._CACHE.clear()
    idx = plan_store.child_settlement_index()
    assert idx["child-1"] == (t1, "done")
    assert {k: v[1] for k, v in idx.items()} == {
        "child-1": "done", "child-2": "failed", "child-3": "stopped",
    }
    assert all(v[0] > 0 for v in idx.values())


def test_index_is_read_only(isolated_home):
    plan = _seed("s-1")
    path = plan_store._plan_path("default", "s-1", plan["plan_id"])
    before = path.stat().st_mtime_ns, path.read_bytes()
    plan_store.child_settlement_index()
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    assert plan_store._CACHE == {}


def test_index_cache_reparses_only_when_file_changes(isolated_home, monkeypatch):
    plan = _seed("s-1")
    _settle("default", "s-1", plan["plan_id"], "it_1", "child-1")
    plan_store._CACHE.clear()
    calls: list[int] = []
    real = jsonx.loads

    def _count(text, *a, **k):
        calls.append(1)
        return real(text, *a, **k)

    monkeypatch.setattr(jsonx, "loads", _count)
    first = plan_store.child_settlement_index()
    n = len(calls)
    assert n >= 1 and first
    for _ in range(3):
        assert plan_store.child_settlement_index() == first
    assert len(calls) == n  # 签名未变：零重解析
    _settle("default", "s-1", plan["plan_id"], "it_2", "child-2")
    plan_store._CACHE.clear()
    second = plan_store.child_settlement_index()
    assert set(second) == {"child-1", "child-2"} and len(calls) > n  # 变了：重解析


def test_index_drops_deleted_and_skips_corrupt_files(isolated_home):
    plan = _seed("s-1")
    _settle("default", "s-1", plan["plan_id"], "it_1", "child-1")
    plan_store._CACHE.clear()
    assert set(plan_store.child_settlement_index()) == {"child-1"}
    plan_store._plan_path("default", "s-1", plan["plan_id"]).write_text("{not json")
    assert plan_store.child_settlement_index() == {}
    plan_store._plan_path("default", "s-1", plan["plan_id"]).unlink()
    assert plan_store.child_settlement_index() == {}
    assert plan_store._CHILD_IDX == {}  # 删除的文件出索引，不泄漏


def test_index_takes_latest_settled_for_same_child(isolated_home):
    p = _seed("s-1")
    plan_store._plan_path("default", "s-1", p["plan_id"]).write_text(
        jsonx.dumps({
            **p,
            "items": [
                {"item_id": "a", "status": "done", "child_session_id": "c", "settled_at": 10.0},
                {"item_id": "b", "status": "failed", "child_session_id": "c", "settled_at": 30.0},
                {"item_id": "bad", "status": "done", "child_session_id": "c", "settled_at": "nan"},
                {"item_id": "zero", "status": "done", "child_session_id": "z", "settled_at": 0},
            ],
        })
    )
    assert plan_store.child_settlement_index() == {"c": (30.0, "failed")}


def test_index_empty_when_no_projects(isolated_home):
    assert plan_store.child_settlement_index() == {}
