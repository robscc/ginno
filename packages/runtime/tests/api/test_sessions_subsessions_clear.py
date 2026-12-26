"""API tests for POST /api/sessions/{id}/subsessions/clear（快速清理已结束子会话）.

语义契约：
- 只清**终态**（subagent done/failed/stopped；delegation stop_reason 非空且非
  running）且后代全部终态的直接子会话；成功 / 失败 / 停止结束的一起清。
- running / waiting / summarizing（含 delegation running）保留并计入 kept_running。
- 终态但仍有未结束后代 → has_live_children 跳过；子树任一会话被团队引用 →
  referenced 跳过。
- 删除语义同单条「清除」：删索引 / checkpoint / 级联后代，工作目录保留，父会话
  不变。
- 显式 ids：只处理指定子会话，not_found / not_child 兜底；重复调用幂等。
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.session_meta import _session_meta_list, _session_meta_upsert

pytestmark = pytest.mark.api

_NOW = time.time()


def _main(sid: str = "p-1", *, title: str = "父会话") -> None:
    _session_meta_upsert("default", {
        "id": sid,
        "title": title,
        "type": "main",
        "created": _NOW - 500,
        "updated": _NOW - 100,
    })


def _sub(
    sid: str,
    *,
    parent: str = "p-1",
    status: str = "done",
    depth: int = 1,
    kind: str = "subagent",
    stop_reason: str | None = None,
) -> dict:
    meta: dict = {
        "id": sid,
        "title": f"子任务 {sid}",
        "type": kind,
        "created": _NOW - 100,
        "updated": _NOW - 50,
        "parent_session_id": parent,
        "depth": depth,
    }
    if kind == "delegation":
        meta["stop_reason"] = stop_reason if stop_reason is not None else "running"
    else:
        meta["subagent"] = {"goal": f"goal {sid}", "status": status, "result_summary": ""}
    _session_meta_upsert("default", meta)
    return meta


def _index() -> dict[str, dict]:
    return {str(m.get("id")): m for m in _session_meta_list("default") if m.get("id")}


def _checkpoint(sid: str, slug: str = "default"):
    cp = paths.project_sessions_dir(slug) / f"{sid}.json"
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text('{"checkpoints": []}')
    return cp


def _files_dir(sid: str, slug: str = "default"):
    d = paths.session_files_dir(slug, sid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "artifact.md").write_text("kept")
    return d


def _clear(client, parent: str, ids: list[str] | None = None):
    body = {} if ids is None else {"ids": ids}
    r = client.post(f"/api/sessions/{parent}/subsessions/clear", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _skipped_map(result: dict) -> dict[str, dict]:
    return {row["id"]: row for row in result["skipped"]}


def test_clear_finished_subsessions_mixed_states(client):
    _main("p-1")
    _sub("sub-done", status="done")
    _sub("grand-done", parent="sub-done", status="done", depth=2)
    _sub("sub-failed", status="failed")
    _sub("sub-stopped", status="stopped")
    _sub("sub-running", status="running")
    _sub("sub-waiting", status="waiting")
    _sub("sub-summarizing", status="summarizing")
    _sub("sub-done-live-kid", status="done")
    _sub("grand-running", parent="sub-done-live-kid", status="running", depth=2)
    _sub("del-ok", kind="delegation", stop_reason="success")
    _sub("del-err", kind="delegation", stop_reason="error")
    _sub("del-running", kind="delegation", stop_reason="running")

    checkpoints = {sid: _checkpoint(sid) for sid in ("sub-done", "grand-done", "sub-failed", "del-ok")}
    dirs = {sid: _files_dir(sid) for sid in ("sub-done", "del-ok")}

    before = _index()["p-1"]
    r = _clear(client, "p-1")
    assert r["ok"] is True
    assert set(r["cleared"]) == {
        "sub-done", "grand-done", "sub-failed", "sub-stopped", "del-ok", "del-err",
    }
    assert r["kept_running"] == 4
    skipped = _skipped_map(r)
    assert set(skipped) == {
        "sub-running", "sub-waiting", "sub-summarizing", "sub-done-live-kid", "del-running",
    }
    for sid in ("sub-running", "sub-waiting", "sub-summarizing", "del-running"):
        assert skipped[sid]["reason"] == "not_terminal", skipped[sid]
    assert skipped["sub-done-live-kid"]["reason"] == "has_live_children"
    assert skipped["sub-done-live-kid"]["live_children"] == ["grand-running"]

    # 索引：清掉的不在，保留的都在，父会话原样
    idx = _index()
    for sid in r["cleared"]:
        assert sid not in idx
    for sid in ("p-1", "sub-running", "sub-waiting", "sub-summarizing",
                "sub-done-live-kid", "grand-running", "del-running"):
        assert sid in idx, sid
    assert idx["p-1"] == before

    # checkpoint 删掉；工作目录保留（与单条「清除」一致）
    for sid, cp in checkpoints.items():
        assert not cp.exists(), sid
    for sid, d in dirs.items():
        assert d.is_dir(), sid
        assert (d / "artifact.md").read_text() == "kept"

    # 幂等：再清一次只报 not_terminal，不会误删
    again = _clear(client, "p-1")
    assert again["cleared"] == []
    assert again["kept_running"] == 4
    idx = _index()
    assert "sub-running" in idx and "sub-done-live-kid" in idx


def test_clear_skips_referenced_subtree(client):
    from ginno_runtime.teams import store as team_store

    _main("p-1")
    _sub("sub-ref", status="done")
    _sub("sub-done", status="done")
    _sub("sub-ref-kid", parent="sub-ref", status="done", depth=2)
    _sub("grand-ref", parent="sub-ref-kid", status="failed", depth=3)
    team_store.create_team("default", "T", "grand-ref")

    r = _clear(client, "p-1")
    assert r["cleared"] == ["sub-done"]
    skipped = _skipped_map(r)
    assert skipped["sub-ref"]["reason"] == "referenced"
    assert skipped["sub-ref"]["references"], skipped["sub-ref"]
    # 子会话自身未被直接引用，但其子树里 grand-ref 被引用 → 整棵子树保留
    assert "sub-ref-kid" not in skipped
    idx = _index()
    for sid in ("sub-ref", "sub-ref-kid", "grand-ref"):
        assert sid in idx, sid
    assert "sub-done" not in idx


def test_clear_explicit_ids_scope_and_not_found(client):
    _main("p-1")
    _main("p-2")
    _sub("a-done", status="done")
    _sub("a-other", status="done")
    _sub("b-done", parent="p-2", status="done")

    r = _clear(client, "p-1", ids=["a-done", "b-done", "ghost", "a-done"])
    assert r["cleared"] == ["a-done"]
    skipped = _skipped_map(r)
    assert skipped["b-done"]["reason"] == "not_child"
    assert skipped["ghost"]["reason"] == "not_found"
    assert len(r["skipped"]) == 2  # 重复 id 去重
    idx = _index()
    assert "a-done" not in idx
    assert "a-other" in idx and "b-done" in idx

    # 重复调用幂等：已删的变 not_found
    again = _clear(client, "p-1", ids=["a-done"])
    assert again["cleared"] == []
    assert _skipped_map(again)["a-done"]["reason"] == "not_found"

    # 显式空列表 = 不清任何东西（区别于省略 ids = 清全部）
    empty = _clear(client, "p-1", ids=[])
    assert empty["cleared"] == [] and empty["skipped"] == []
    assert "a-other" in _index()


def test_clear_unknown_parent_404(client):
    r = client.post("/api/sessions/does-not-exist/subsessions/clear", json={})
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_clear_ignores_non_subsession_children(client):
    _main("p-1")
    # 无 type / 普通 main 子行不在清理范围（不是 subagent/delegation）
    _session_meta_upsert("default", {
        "id": "weird-main", "title": "weird", "type": "main",
        "parent_session_id": "p-1", "created": _NOW, "updated": _NOW,
    })
    _sub("a-done", status="done")
    r = _clear(client, "p-1")
    assert r["cleared"] == ["a-done"]
    assert "weird-main" in _index()
