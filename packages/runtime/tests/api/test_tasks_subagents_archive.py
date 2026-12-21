"""API tests for P2 任务中心「已完成子代理」：分页查询 + 批量归档/撤销 + 策略状态。

验证主线：

1. **查询契约**：只列终态、状态词汇映射（done→success，cancelled≡stopped）、
   status/agent_id/team_id/origin_kind/完成时间区间筛选、include_archived、
   先筛选后分页、完成时间倒序；
2. **归档语义**：服务端二次校验（running/waiting/pending/未知一律 skipped
   并带 reason；写事务内再校验）、父子保护（存活后代）、跨窗口
   already_archived、request_id 幂等（重放 / 冲突 / 撤销后重执行）；
3. **撤销**：一次性令牌、8 秒有效期、只还原本批写入、rearchived 不动；
4. **只改元数据**：不读 checkpoint、不删结果/产物、不碰会话级 archived；
5. **并发**：多线程同 id 归档恰好一次落盘；同 request_id 并发只提交一次；
6. **性能回归**：索引未变时列表零重解析；一批归档每个项目只写一次索引；
7. **策略状态**：默认关闭的 7 天自动归档 / 30 天保留只读统计，不写 settings。
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ginno_runtime import jsonx, paths, settings_store
from ginno_runtime.api import tasks_overview as api
from ginno_runtime.plans import store as plan_store
from ginno_runtime.session_meta import _session_meta_list, _session_meta_upsert, _write_index

pytestmark = pytest.mark.api

_NOW = time.time()  # 行内时间一律相对真实 now：保留/自动归档统计按真实时钟算


@pytest.fixture(autouse=True)
def _clean_state():
    api.reset_subagent_archive_state_for_tests()
    plan_store.reset_child_settlement_index_for_tests()
    yield
    api.reset_subagent_archive_state_for_tests()
    plan_store.reset_child_settlement_index_for_tests()


def _sub(
    sid: str,
    *,
    status: str = "done",
    parent: str = "p-1",
    agent_id: str | None = "dev",
    updated: float | None = None,
    slug: str = "default",
    **sa,
) -> None:
    meta = {
        "id": sid,
        "title": f"子任务 {sid}",
        "type": "subagent",
        "created": _NOW - 100,
        "updated": updated if updated is not None else _NOW,
        "parent_session_id": parent,
        "depth": 1,
        "agent_id": agent_id,
        "subagent": {"goal": f"goal {sid}", "status": status, "result_summary": f"结果 {sid}", **sa},
    }
    _session_meta_upsert(slug, meta)


def _main(sid: str = "p-1", *, agent_id: str = "dev", team: str | None = None) -> None:
    meta = {"id": sid, "title": "主会话", "type": "", "created": _NOW - 200, "updated": _NOW, "agent_id": agent_id}
    if team:
        meta["team_id"] = team
    _session_meta_upsert("default", meta)


def _meta(sid: str) -> dict | None:
    return next((m for m in _session_meta_list("default") if m.get("id") == sid), None)


def _get(client, path: str, **params):
    r = client.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _archive(client, ids, request_id=None):
    body = {"session_ids": ids}
    if request_id:
        body["request_id"] = request_id
    r = client.post("/api/tasks/subagents/archive", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(data: dict) -> list[str]:
    return [r["session_id"] for r in data["subagents"]]


# ---- 词汇与路由 ---------------------------------------------------------------


def test_terminal_vocabulary_pinned_to_scheduler():
    from ginno_runtime.subagent_scheduler import TERMINAL_STATUSES

    assert api.SUBAGENT_TERMINAL == tuple(TERMINAL_STATUSES)


def test_routes_registered_and_not_shadowed_by_task_id(client):
    """/api/tasks/{task_id} 也在 app 上：/api/tasks/subagents 必须命中本端点。"""
    r = client.get("/api/tasks/subagents")
    assert r.status_code == 200 and r.json() == {
        "ok": True, "subagents": [], "total": 0, "offset": 0, "limit": 50,
        "status_counts": {"success": 0, "failed": 0, "stopped": 0},
    }
    assert client.get("/api/tasks/subagents/archive/status").json()["policy"]["auto_archive_enabled"] is False


def test_openapi_declares_subagent_endpoints():
    from ginno_runtime import server

    paths_ = server.app.openapi()["paths"]
    assert {m for m in paths_["/api/tasks/subagents"]} == {"get"}
    assert {m for m in paths_["/api/tasks/subagents/archive"]} == {"post"}
    assert {m for m in paths_["/api/tasks/subagents/archive/undo"]} == {"post"}
    assert {m for m in paths_["/api/tasks/subagents/archive/status"]} == {"get"}
    props = paths_["/api/tasks/subagents/archive"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]["$ref"]
    name = props.rsplit("/", 1)[-1]
    schema = server.app.openapi()["components"]["schemas"][name]
    assert set(schema["properties"]) == {"session_ids", "request_id"}
    assert schema["additionalProperties"] is False


# ---- 查询 ---------------------------------------------------------------------


def test_list_only_terminal_with_status_mapping_and_sort(client):
    _main()
    _sub("s-done", updated=_NOW - 10)
    _sub("s-failed", status="failed", updated=_NOW - 5)
    _sub("s-stopped", status="stopped", updated=_NOW - 1)
    _sub("s-running", status="running")
    _sub("s-waiting", status="waiting")
    _sub("s-unknown", status=None)
    data = _get(client, "/api/tasks/subagents")
    assert _ids(data) == ["s-stopped", "s-failed", "s-done"]  # 完成时间倒序
    assert [r["status"] for r in data["subagents"]] == ["stopped", "failed", "success"]
    assert data["total"] == 3 and data["status_counts"] == {"success": 1, "failed": 1, "stopped": 1}
    row = data["subagents"][2]
    assert row["session_id"] == "s-done" and row["parent_session_id"] == "p-1"
    assert row["archived"] is False and row["archived_at"] is None
    assert row["completed_at"] == _NOW - 10 and row["completed_at_source"] == "session_updated"
    assert row["agent_id"] == "dev" and row["origin_kind"] == "agent" and row["team_id"] is None
    assert row["result_summary"] == "结果 s-done" and row["goal"] == "goal s-done"


@pytest.mark.parametrize(
    "status, expected",
    [
        ("success", ["s-done"]), ("done", ["s-done"]), ("failed", ["s-failed"]),
        ("stopped", ["s-stopped"]), ("cancelled", ["s-stopped"]),
    ],
)
def test_status_filter(client, status, expected):
    _main()
    _sub("s-done", updated=_NOW - 10)
    _sub("s-failed", status="failed", updated=_NOW - 20)
    _sub("s-stopped", status="stopped", updated=_NOW - 30)
    assert _ids(_get(client, "/api/tasks/subagents", status=status)) == expected


def test_invalid_status_and_origin_rejected(client):
    assert client.get("/api/tasks/subagents", params={"status": "running"}).status_code == 422
    assert client.get("/api/tasks/subagents", params={"origin_kind": "robot"}).status_code == 422
    assert client.get("/api/tasks/subagents", params={"limit": 501}).status_code == 422
    assert client.get("/api/tasks/subagents", params={"offset": -1}).status_code == 422
    assert client.get(
        "/api/tasks/subagents", params={"completed_from": 10, "completed_to": 5}
    ).status_code == 422


def test_agent_team_origin_filters(client):
    _main("p-dev", agent_id="dev")
    _main("p-op", agent_id="ops")
    _sub("a-dev", parent="p-dev")
    _sub("a-op", parent="p-op", agent_id=None)  # 子会话无 agent_id → 沿父会话
    _sub("a-none", parent="ghost", agent_id=None)  # 无身份 → unknown
    data = _get(client, "/api/tasks/subagents", agent_id="ops")
    assert _ids(data) == ["a-op"] and data["subagents"][0]["agent_id"] == "ops"
    assert _ids(_get(client, "/api/tasks/subagents", agent_id="dev")) == ["a-dev"]
    assert _ids(_get(client, "/api/tasks/subagents", origin_kind="unknown")) == ["a-none"]
    assert _get(client, "/api/tasks/subagents", origin_kind="agent")["total"] == 2
    assert _ids(_get(client, "/api/tasks/subagents", team_id="no-such-team")) == []


def test_completed_range_filter_is_inclusive(client):
    _main()
    _sub("r-in", updated=_NOW - 50)
    _sub("r-lo", updated=_NOW - 100)
    _sub("r-hi", updated=_NOW - 10)
    _sub("r-none", updated=None, created=_NOW)
    _session_meta_upsert("default", {**_meta("r-none"), "updated": 0, "created": 0})  # 完全没有时间
    data = _get(client, "/api/tasks/subagents", completed_from=_NOW - 60, completed_to=_NOW - 40)
    assert _ids(data) == ["r-in"]
    data = _get(client, "/api/tasks/subagents", completed_from=_NOW - 100)
    assert _ids(data) == ["r-hi", "r-in", "r-lo"]  # 无完成时间的行被排除


def test_pagination_filters_before_slicing(client):
    _main()
    for i in range(25):
        _sub(f"s-{i:02d}", updated=_NOW - i)
    for i in range(25, 40):
        _sub(f"n-{i:02d}", status="failed", updated=_NOW - 1000 - i)
    p1 = _get(client, "/api/tasks/subagents", status="success", limit=10, offset=0)
    p2 = _get(client, "/api/tasks/subagents", status="success", limit=10, offset=10)
    p3 = _get(client, "/api/tasks/subagents", status="success", limit=10, offset=20)
    assert p1["total"] == 25 and p1["limit"] == 10 and p1["offset"] == 0
    assert len(p1["subagents"]) == len(p2["subagents"]) == 10 and len(p3["subagents"]) == 5
    all_ids = _ids(p1) + _ids(p2) + _ids(p3)
    assert len(set(all_ids)) == 25 and all(i.startswith("s-") for i in all_ids)
    assert _ids(p1)[:2] == ["s-00", "s-01"]
    assert _get(client, "/api/tasks/subagents", offset=99)["subagents"] == []


def test_completed_at_prefers_meta_then_plan_item(client):
    _main()
    _sub("c-meta", completed_at=111.0)
    _sub("c-plan")
    plan = plan_store.create_plan(
        "p-1", slug="default", title="t", items=[{"agent_type": "implementer", "goal": "a"}]
    )
    plan_store.mark_running("default", "p-1", plan["plan_id"], "it_1", "c-plan")
    plan_store.mark_settled("default", "p-1", plan["plan_id"], "it_1", "done")
    settled = plan["items"] and plan_store.get_plan("default", "p-1", plan["plan_id"])["items"][0]["settled_at"]
    rows = {r["session_id"]: r for r in _get(client, "/api/tasks/subagents")["subagents"]}
    assert rows["c-meta"]["completed_at"] == 111.0 and rows["c-meta"]["completed_at_source"] == "meta"
    assert rows["c-plan"]["completed_at"] == settled and rows["c-plan"]["completed_at_source"] == "plan_item"


# ---- 归档：终态校验 / 父子保护 / already_archived --------------------------------


def test_archive_only_terminal_others_skipped_with_reason(client):
    _main()
    _sub("ok-done")
    _sub("ok-failed", status="failed")
    _sub("ok-stopped", status="stopped")
    _sub("run", status="running")
    _sub("wait", status="waiting")
    _sub("weird", status="paused")
    data = _archive(client, ["ok-done", "run", "wait", "weird", "pending-never-spawned", "p-1", "ok-failed", "ok-stopped"])
    assert data["ok"] is True
    assert [a["session_id"] for a in data["archived"]] == ["ok-done", "ok-failed", "ok-stopped"]
    assert data["archived_count"] == 3 and data["undo_token"]
    assert data["undo_expires_at"] - data["archived"][0]["archived_at"] == pytest.approx(api.ARCHIVE_UNDO_TTL_S)
    by = {s["session_id"]: s for s in data["skipped"]}
    assert by["run"]["reason"] == "not_terminal" and by["run"]["status"] == "running"
    assert by["wait"] == {"session_id": "wait", "reason": "not_terminal", "status": "waiting"}
    assert by["weird"]["status"] == "paused"
    assert by["pending-never-spawned"]["reason"] == "not_found"  # pending 条目没有会话行
    assert by["p-1"]["reason"] == "not_found"  # 主会话不是子代理
    assert data["already_archived"] == []
    # 落盘的只有元数据
    sa = _meta("ok-done")["subagent"]
    assert sa["archived_by"] == "user" and sa["status"] == "done" and sa["result_summary"] == "结果 ok-done"
    assert sa["archive_request_id"] is None
    assert all("archived_at" not in _meta(s)["subagent"] for s in ("run", "wait", "weird"))


def test_archive_skips_when_a_descendant_is_live(client):
    _main()
    _sub("parent-done")
    _sub("kid-live", parent="parent-done", status="running")
    _sub("kid-done", parent="parent-done", status="done")
    _sub("grandson", parent="kid-done", status="waiting")
    data = _archive(client, ["parent-done", "kid-done", "kid-live"])
    assert data["archived"] == [] and data["undo_token"] is None
    by = {s["session_id"]: s for s in data["skipped"]}
    assert by["parent-done"]["session_id"] == "parent-done"
    assert by["parent-done"]["reason"] == "has_live_children"
    assert set(by["parent-done"]["children"]) == {"kid-live", "grandson"}
    assert by["kid-done"]["reason"] == "has_live_children"  # 孙代存活同样保护
    assert by["kid-live"]["reason"] == "not_terminal"
    # 后代终态后即可归档
    _sub("kid-live", parent="parent-done", status="stopped")
    _sub("grandson", parent="kid-done", status="done")
    data = _archive(client, ["parent-done", "kid-done"])
    assert [a["session_id"] for a in data["archived"]] == ["parent-done", "kid-done"]


def test_archive_rechecks_inside_write_transaction(monkeypatch):
    """快照说终态、落盘前被改成 running：第二道校验必须拦住。"""
    _main()
    _sub("flip", status="done")
    stale = api._scan_subagents()
    monkeypatch.setattr(api, "_scan_subagents", lambda: stale)
    _sub("flip", status="running")  # 真实索引已变，快照未变
    data = api.archive_subagents(["flip"])
    assert data["archived"] == [] and data["undo_token"] is None
    assert data["skipped"] == [
        {"session_id": "flip", "reason": "not_terminal", "status": "running", "rechecked": True}
    ]
    assert "archived_at" not in _meta("flip")["subagent"]


def test_archived_hidden_unless_include_archived(client):
    _main()
    _sub("a", updated=_NOW - 1)
    _sub("b", updated=_NOW - 2)
    _archive(client, ["a"])
    assert _ids(_get(client, "/api/tasks/subagents")) == ["b"]
    data = _get(client, "/api/tasks/subagents", include_archived=True)
    assert _ids(data) == ["a", "b"] and data["total"] == 2
    assert data["subagents"][0]["archived"] is True and data["subagents"][0]["archived_by"] == "user"
    # 已归档的仍参与 status 筛选与计数
    assert _get(client, "/api/tasks/subagents", status="success")["total"] == 1
    assert _get(client, "/api/tasks/subagents", status="success", include_archived=True)["total"] == 2


def test_cross_window_already_archived_and_rearchived_protection(client):
    _main()
    _sub("w", updated=_NOW - 1)
    first = _archive(client, ["w"])
    second = _archive(client, ["w"])  # 另一窗口重复提交：不报错、不重写
    assert second["archived"] == [] and second["undo_token"] is None
    assert second["already_archived"] == [
        {"session_id": "w", "archived_at": first["archived"][0]["archived_at"], "archived_by": "user"}
    ]
    assert _meta("w")["subagent"]["archived_at"] == first["archived"][0]["archived_at"]
    undo = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": first["undo_token"]})
    assert undo.status_code == 200 and undo.json()["unarchived"] == ["w"]
    assert "archived_at" not in _meta("w")["subagent"]
    third = _archive(client, ["w"])  # 重新归档：新时间戳、新令牌
    assert third["archived_count"] == 1 and third["undo_token"] != first["undo_token"]
    again = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": first["undo_token"]})
    assert again.status_code == 404 and again.json()["code"] == "UNDO_UNKNOWN"  # 令牌一次性
    assert _meta("w")["subagent"]["archived_at"] == third["archived"][0]["archived_at"]


def test_undo_only_reverts_rows_still_stamped_by_this_batch(client):
    _main()
    _sub("x", updated=_NOW - 1)
    _sub("y", updated=_NOW - 2)
    tok = _archive(client, ["x", "y"])["undo_token"]
    # 另一窗口先撤销了 y 再重新归档（不同时间戳）
    _session_meta_upsert("default", {**_meta("y"), "subagent": {**_meta("y")["subagent"], "archived_at": 123.0}})
    data = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": tok}).json()
    assert data["unarchived"] == ["x"]
    assert data["skipped"] == [{"session_id": "y", "reason": "rearchived"}]
    assert _meta("y")["subagent"]["archived_at"] == 123.0


def test_undo_expiry_and_unknown_token(client):
    _main()
    _sub("e", updated=_NOW - 1)
    tok = _archive(client, ["e"])["undo_token"]
    r = client.post("/api/tasks/subagents/archive/undo", json={"undo_token": "nope"})
    assert r.status_code == 404
    assert r.json() == {"ok": False, "code": "UNDO_UNKNOWN", "error": "undo_token 不存在或已使用"}
    t0 = time.time()
    with pytest.raises(api.SubagentArchiveError) as ei:  # 8 秒后过期
        api.undo_subagent_archive(tok, now=t0 + api.ARCHIVE_UNDO_TTL_S + 0.5)
    assert ei.value.status_code == 409 and ei.value.code == "UNDO_EXPIRED"
    assert _meta("e")["subagent"]["archived_at"]  # 过期撤销不改状态，令牌作废
    with pytest.raises(api.SubagentArchiveError) as ei:
        api.undo_subagent_archive(tok, now=t0 + 1)  # 一次性：过期尝试后也不能再用
    assert ei.value.code == "UNDO_UNKNOWN"
    _sub("e2", updated=_NOW - 1)
    tok2 = api.archive_subagents(["e2"])["undo_token"]
    fresh = api.undo_subagent_archive(tok2, now=time.time() + api.ARCHIVE_UNDO_TTL_S - 0.5)
    assert fresh["unarchived"] == ["e2"]
    _sub("e3", updated=_NOW - 1)
    tok3 = api.archive_subagents(["e3"])["undo_token"]
    with pytest.raises(api.SubagentArchiveError) as ei:  # 保留期过后按未知令牌处理
        api.undo_subagent_archive(tok3, now=time.time() + api.ARCHIVE_UNDO_RETAIN_S + 1)
    assert ei.value.code == "UNDO_UNKNOWN"


def test_request_validation(client):
    assert client.post("/api/tasks/subagents/archive", json={"session_ids": []}).status_code == 422
    assert client.post("/api/tasks/subagents/archive", json={"session_ids": ["a"], "extra": 1}).status_code == 422
    assert client.post("/api/tasks/subagents/archive", json={"session_ids": [f"s{i}" for i in range(201)]}).status_code == 422
    assert client.post("/api/tasks/subagents/archive/undo", json={"undo_token": ""}).status_code == 422
    assert client.post("/api/tasks/subagents/archive/undo", json={}).status_code == 422


# ---- 幂等 ---------------------------------------------------------------------


def test_request_id_replay_conflict_and_reexecute_after_undo(client):
    _main()
    _sub("i1", updated=_NOW - 1)
    _sub("i2", updated=_NOW - 2)
    first = _archive(client, ["i1", "i2"], request_id="req-1")
    replay = _archive(client, ["i1", "i2"], request_id="req-1")
    assert replay.pop("idempotent_replay") is True
    assert replay == first  # 同一 undo_token、同一结果
    assert _meta("i1")["subagent"]["archive_request_id"] == "req-1"
    r = client.post("/api/tasks/subagents/archive", json={"session_ids": ["i1"], "request_id": "req-1"})
    assert r.status_code == 409 and r.json()["code"] == "REQUEST_ID_CONFLICT"
    client.post("/api/tasks/subagents/archive/undo", json={"undo_token": first["undo_token"]})
    again = _archive(client, ["i1", "i2"], request_id="req-1")  # 撤销后重试：重新执行
    assert "idempotent_replay" not in again and again["archived_count"] == 2
    assert again["undo_token"] != first["undo_token"]
    assert _meta("i1")["subagent"]["archived_at"] != first["archived"][0]["archived_at"]


def test_request_id_without_any_archive_is_not_recorded(client):
    _main()
    _sub("z", status="running")
    _archive(client, ["z"], request_id="req-none")
    _sub("z", status="done")
    # 全部 skipped 的请求不留幂等记录：状态变化后同 request_id 重试会真正执行
    data = _archive(client, ["z"], request_id="req-none")
    assert data["archived_count"] == 1


# ---- 只改元数据 ----------------------------------------------------------------


def test_archive_touches_only_index_metadata(client, monkeypatch):
    _main()
    _sub("m", updated=_NOW - 1)
    sess_dir = paths.session_files_dir("default", "m")
    (sess_dir / "checkpoints").mkdir(parents=True, exist_ok=True)
    (sess_dir / "checkpoints" / "big.json").write_text(json.dumps({"blob": "x" * 200_000}))
    (sess_dir / f"{_NOW}.jsonl").write_text('{"role":"assistant","content":"结果"}\n')
    (sess_dir / "artifacts").mkdir()
    (sess_dir / "artifacts" / "out.md").write_text("# 产物")
    before = {str(p.relative_to(sess_dir)): p.stat().st_mtime_ns for p in sess_dir.rglob("*") if p.is_file()}
    writes = _count_index_writes(monkeypatch)

    opened: list[str] = []
    real_open, real_read_text = Path.open, Path.read_text

    def _rec_open(self, *a, **k):
        opened.append(str(self))
        return real_open(self, *a, **k)

    def _rec_read_text(self, *a, **k):
        opened.append(str(self))
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(Path, "open", _rec_open)
    monkeypatch.setattr(Path, "read_text", _rec_read_text)
    data = _archive(client, ["m"])
    tok = data["undo_token"]
    client.post("/api/tasks/subagents/archive/undo", json={"undo_token": tok})
    assert not [p for p in opened if "checkpoint" in p or p.endswith(".jsonl") or "artifacts" in p], opened

    after = {str(p.relative_to(sess_dir)): p.stat().st_mtime_ns for p in sess_dir.rglob("*") if p.is_file()}
    assert set(after) == set(before)  # 没删任何结果/产物
    for name in after:
        if "checkpoints" in name or name.endswith(".jsonl") or "artifacts" in name:
            assert after[name] == before[name]
    assert len(writes) == 2  # 归档一次 + 撤销一次，各一次索引写
    row = _meta("m")
    assert "archived" not in row and "archived_auto" not in row  # 不碰会话级归档旗标
    assert row["updated"] == _NOW - 1  # 不 bump updated（不改侧栏排序）
    assert row["subagent"]["result_summary"] == "结果 m"
    assert set(_meta("m")["subagent"]) >= {"goal", "status", "result_summary"}


# ---- 并发 ---------------------------------------------------------------------


def _count_index_writes(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = _write_index
    from ginno_runtime import session_meta

    def _wrapped(slug, items):
        calls.append(1)
        return real(slug, items)

    monkeypatch.setattr(session_meta, "_write_index", _wrapped)
    return calls


def test_concurrent_archive_same_ids_commits_exactly_once(client, monkeypatch):
    _main()
    _sub("c1", updated=_NOW - 1)
    writes = _count_index_writes(monkeypatch)
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: _archive(client, ["c1"]), range(16)))
    assert sum(r["archived_count"] for r in results) == 1
    assert sum(len(r["already_archived"]) for r in results) == 15
    stamps = {a["archived_at"] for r in results for a in r["archived"]}
    assert len(stamps) == 1 and len(writes) == 1
    assert _meta("c1")["subagent"]["archived_at"] in stamps


def test_concurrent_same_request_id_yields_single_logical_result(client, monkeypatch):
    _main()
    for i in range(20):
        _sub(f"r{i}", updated=_NOW - 1 - i)
    writes = _count_index_writes(monkeypatch)
    ids = [f"r{i}" for i in range(20)]
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: _archive(client, ids, request_id="same"), range(16)))
    tokens = {r["undo_token"] for r in results}
    assert len(tokens) == 1 and next(iter(tokens))
    assert sum(1 for r in results if r.get("idempotent_replay")) == 15
    assert all(r["archived_count"] == 20 for r in results)
    assert len(writes) == 1
    assert all(_meta(i)["subagent"]["archived_at"] for i in ids)


def test_concurrent_mixed_batches_are_serialized(client, monkeypatch):
    _main()
    for i in range(40):
        _sub(f"m{i}", updated=_NOW - 1 - i)
    batches = [[f"m{i}" for i in range(k, k + 10)] for k in range(0, 40, 10)] * 3  # 每批重复 3 次
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(lambda b: _archive(client, b), batches))
    assert sum(r["archived_count"] for r in results) == 40
    assert sum(len(r["already_archived"]) for r in results) == 80
    assert all(_meta(f"m{i}")["subagent"].get("archived_at") for i in range(40))


# ---- 性能回归 -----------------------------------------------------------------


def test_list_does_not_reparse_unchanged_index(client, monkeypatch):
    _main()
    for i in range(300):
        _sub(f"perf-marker-{i:03d}", updated=_NOW - i, result_summary="x" * 300)
    parsed: list[int] = []
    real = jsonx.loads

    def _counting(text, *a, **k):
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if "perf-marker" in (text if isinstance(text, str) else ""):
            parsed.append(1)
        return real(text, *a, **k)

    monkeypatch.setattr(jsonx, "loads", _counting)
    assert _get(client, "/api/tasks/subagents", limit=500)["total"] == 300
    cold = len(parsed)
    assert cold == 1  # 冷启动解析一次（造数写盘使缓存失效）
    for _ in range(5):
        assert _get(client, "/api/tasks/subagents", limit=500)["total"] == 300
    assert len(parsed) == cold  # 索引未变：零重解析
    _sub("perf-marker-new", updated=_NOW)  # 写方 upsert 命中旧缓存并使之失效
    assert _get(client, "/api/tasks/subagents", limit=500)["total"] == 301
    assert _get(client, "/api/tasks/subagents", limit=500)["total"] == 301
    assert len(parsed) == cold + 1  # 索引变了：首个请求恰好重解析一次
    assert _get(client, "/api/tasks/subagents", limit=500)["total"] == 301
    assert len(parsed) == cold + 1  # 随后又是零解析


def test_archive_batch_writes_index_once_per_project(client, monkeypatch):
    _main()
    for slug in ("default", "other"):
        for i in range(50):
            _sub(f"w-{slug}-{i}", updated=_NOW - i, slug=slug, parent=f"p-{slug}")
        _main(f"p-{slug}")
    writes = _count_index_writes(monkeypatch)
    data = _archive(client, [f"w-{s}-{i}" for s in ("default", "other") for i in range(50)])
    assert data["archived_count"] == 100 and len(writes) == 2


# ---- 策略状态 -----------------------------------------------------------------


def test_archive_status_defaults_off_and_reads_settings(client):
    _main()
    _sub("done-new", updated=_NOW - 60)
    _sub("done-old", updated=time.time() - 8 * 86400)
    _sub("run", status="running")
    _sub("arc-fresh", updated=_NOW - 60, archived_at=time.time() - 3600)
    _sub("arc-soon", updated=_NOW - 60, archived_at=time.time() - 24 * 86400)
    _sub("arc-old", updated=_NOW - 60, archived_at=time.time() - 31 * 86400)
    data = _get(client, "/api/tasks/subagents/archive/status")
    assert data["policy"] == {
        "auto_archive_enabled": False, "auto_archive_after_days": 7, "retention_days": 30,
        "retention_purge": "hint_only", "source": "default",
    }
    assert data["stats"] == {"archived_total": 3, "retention_expiring": 1, "past_retention": 1,
                             "auto_archive_candidates": 1}
    assert data["undo_ttl_s"] == api.ARCHIVE_UNDO_TTL_S == 8.0

    sp = paths.settings_path()
    before = sp.read_bytes()
    settings_store.atomic_write({**json.loads(before), "subagent": {"auto_archive": {
        "enabled": True, "after_days": 3, "retention_days": 10}}})
    cfg_bytes = sp.read_bytes()
    data = _get(client, "/api/tasks/subagents/archive/status")
    assert data["policy"] == {
        "auto_archive_enabled": True, "auto_archive_after_days": 3, "retention_days": 10,
        "retention_purge": "hint_only", "source": "settings",
    }
    assert sp.read_bytes() == cfg_bytes  # 只读，不写 settings
    # 旧归档（31 天）超过 10 天保留；未归档 8 天的完成项满足 3 天时限
    assert data["stats"]["past_retention"] == 2 and data["stats"]["auto_archive_candidates"] == 1
    assert "archived_at" in _meta("arc-old")["subagent"]  # 不自动清理


def test_policy_tolerates_bad_values(client):
    settings_store.atomic_write({"subagent": {"auto_archive": {"enabled": "yes", "after_days": "x", "retention_days": -5}}})
    pol = api.auto_archive_policy()
    assert pol["auto_archive_enabled"] is False and pol["auto_archive_after_days"] == 7
    assert pol["retention_days"] == 1 and pol["source"] == "settings"
