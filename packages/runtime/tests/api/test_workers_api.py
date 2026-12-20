"""API tests for /api/workers — worker registry 刷新/清理的最小后端契约
（2026-12-20 注册表状态回收）。

* GET  /api/workers            → 花名册行（status 含 stale、行带 last_hb）
* POST /api/workers/refresh    → 立即跑一次定期检查（活性复核 + 强制终态）
* POST /api/workers/clear      → 清理 stale（指定 session_id 或全部）

lifespan 启动段已跑过重启扫描；用例在 client 起来之后再造「执行器已退出」
的进程内形状（登记泄漏 + 心跳超时），验证 HTTP 面与 liveness 契约一致。
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import server_shared
from ginno_runtime.session_meta import _find_meta, _session_meta_upsert

pytestmark = pytest.mark.api


def _seed_running(sid: str, *, age: float = 3600.0) -> None:
    now = time.time()
    _session_meta_upsert("default", {
        "id": sid, "title": f"t-{sid}", "type": "subagent", "depth": 1,
        "created": now, "updated": now,
        "subagent": {"goal": "分析", "status": "running", "result_summary": ""},
    })
    server_shared._RUNNING_TURNS[sid] = f"turn-{sid}"
    server_shared._RUNNING_TURNS_AT[sid] = now - age
    server_shared._WORKER_HB[sid] = now - age


@pytest.fixture(autouse=True)
def _clean_regs():
    for table in (
        server_shared._RUNNING_TURNS,
        server_shared._RUNNING_TURNS_AT,
        server_shared._MANAGED_TURNS,
        server_shared._WORKER_HB,
        server_shared._EXEC_TURN_TASKS,
        server_shared._WAKE_TURN_TASKS,
    ):
        table.clear()
    yield
    for table in (
        server_shared._RUNNING_TURNS,
        server_shared._RUNNING_TURNS_AT,
        server_shared._MANAGED_TURNS,
        server_shared._WORKER_HB,
        server_shared._EXEC_TURN_TASKS,
        server_shared._WAKE_TURN_TASKS,
    ):
        table.clear()


def _rows(client, **params) -> dict:
    r = client.get("/api/workers", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_workers_list_marks_leaked_registration_stale(client):
    _seed_running("W-leak")
    body = _rows(client, status_filter="stale")
    assert body["ok"] is True
    (row,) = body["rows"]
    assert row["session_id"] == "W-leak" and row["status"] == "stale"
    assert isinstance(row["last_hb"], (int, float))
    assert body["counts"]["stale"] == 1
    assert _rows(client)["counts"].get("working", 0) == 0


def test_refresh_forces_terminal_and_clear_handles_rest(client, monkeypatch):
    from ginno_runtime import subagent_scheduler as sched

    async def no_report(slug, sid):
        return ""

    monkeypatch.setattr(sched, "_final_report_text", no_report)
    monkeypatch.setattr(sched, "_wake_parent_turn", _noop_wake)
    _seed_running("W-leak")
    r = client.post("/api/workers/refresh")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["forced"] == 1 and body["alive"] == 0
    assert "W-leak" not in server_shared._RUNNING_TURNS
    assert _find_meta("W-leak")[0]["subagent"]["status"] == "failed"
    assert _rows(client)["counts"].get("stale", 0) == 0

    # 清理：没有 stale 了 → 空回执；不存在的 id → failed 列表
    r = client.post("/api/workers/clear", json={})
    assert r.status_code == 200 and r.json() == {"ok": True, "cleared": [], "failed": []}
    r = client.post("/api/workers/clear", json={"session_id": "ghost"})
    assert r.json()["failed"][0]["session_id"] == "ghost"


async def _noop_wake(parent_id, text, extra_kwargs, steer_origin=""):
    return "ran"
