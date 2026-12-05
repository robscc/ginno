"""Unit tests for the file-backed stores: todos, workflows, artifacts."""

from __future__ import annotations

import pytest

from ginno_runtime import artifacts as art_store
from ginno_runtime import workflows as wf_store
from ginno_runtime.todos import store as todo_store

pytestmark = pytest.mark.unit


# ----------------------------- todos ----------------------------- #
def test_todo_create_assigns_defaults(isolated_home):
    t = todo_store.create_todo({"title": "Write tests"})
    assert t["id"]
    assert t["title"] == "Write tests"
    assert t["priority"] == "medium"
    assert t["done"] is False
    assert t["completed_at"] is None


def test_todo_create_requires_title(isolated_home):
    with pytest.raises(ValueError):
        todo_store.create_todo({"title": "   "})


def test_todo_update_done_sets_completed_at(isolated_home):
    t = todo_store.create_todo({"title": "x"})
    updated = todo_store.update_todo(t["id"], {"done": True})
    assert updated["done"] is True
    assert updated["completed_at"] is not None
    # un-done clears it
    assert todo_store.update_todo(t["id"], {"done": False})["completed_at"] is None


def test_todo_update_unknown_returns_none(isolated_home):
    assert todo_store.update_todo("nope", {"done": True}) is None


def test_todo_delete(isolated_home):
    t = todo_store.create_todo({"title": "x"})
    assert todo_store.delete_todo(t["id"]) is True
    assert todo_store.delete_todo(t["id"]) is False
    assert todo_store.list_todos() == []


def test_todo_seed_when_empty(isolated_home):
    todo_store.ensure_seeded()
    assert len(todo_store.list_todos()) == 7
    # idempotent
    todo_store.ensure_seeded()
    assert len(todo_store.list_todos()) == 7


# ------------------- todos 数据安全（2026-11-03 清单蒸发事故） ------------------- #
def test_todo_corrupt_file_is_quarantined_not_rebuilt(isolated_home):
    """旧版：半截 JSON → _read 静默返回 [] → 下一次 create 把只剩新条目的
    列表整表写回，旧数据无痕蒸发。现在：损坏文件先挪去 .corrupt-<ts> 留
    现场，从空表继续——现场可人工找回。"""
    from ginno_runtime import paths

    paths.todos_path().write_text('[{"id": "a", "title": "旧条目", "done": false')  # 半截
    t = todo_store.create_todo({"title": "新条目"})
    assert [x["title"] for x in todo_store.list_todos()] == ["新条目"]
    leftovers = list(paths.todos_path().parent.glob("todos.json.corrupt-*"))
    assert leftovers, "损坏现场必须保留"
    assert "旧条目" in leftovers[0].read_text()
    assert t["id"]


def test_todo_write_is_atomic(isolated_home, monkeypatch):
    """写走 tmp + os.replace：任何时刻磁盘上要么是完整旧表要么是完整新表，
    并发读者永远不会看到半截 JSON（也无 .tmp 残留）。

    探针设在 OS 边界（``atomic_json`` 命名空间里的 ``os.replace``）：replace
    是目标文件内容发生变化的唯一时刻——此刻目标必须仍是完整旧表、来源必须
    是**同目录**已写完的完整新表（同文件系统 rename 才是原子的）。直接
    ``write_text`` 覆盖目标的非原子实现一次 replace 都不会发生。
    """
    import json as _json
    import os
    from pathlib import Path

    from ginno_runtime import atomic_json, paths

    todo_store.create_todo({"title": "a"})
    p = paths.todos_path()
    assert [t["title"] for t in _json.loads(p.read_text())] == ["a"]  # 完整合法

    publishes: list[tuple[Path, Path]] = []
    real_os = os

    class _OsSpy:
        """只拦 os.replace，其余属性透传；作用域仅限 atomic_json 的命名空间。"""

        def __getattr__(self, name: str):
            return getattr(real_os, name)

        def replace(self, src, dst, *args, **kwargs):
            src, dst = Path(src), Path(dst)
            if dst == p:
                assert [t["title"] for t in _json.loads(dst.read_text())] == ["a"], (
                    "发布前一刻读者看到的必须仍是完整旧表"
                )
                assert [t["title"] for t in _json.loads(src.read_text())] == ["a", "b"], (
                    "待发布的 tmp 必须已是完整新表"
                )
                publishes.append((src, dst))
            return real_os.replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(atomic_json, "os", _OsSpy())

    todo_store.create_todo({"title": "b"})

    assert len(publishes) == 1, f"一次写入恰好一次原子发布，实际 {publishes}"
    src, dst = publishes[0]
    assert dst == p
    assert src.parent == p.parent, "tmp 必须与目标同目录（跨文件系统 rename 不原子）"
    assert src != p and src.name.endswith(".tmp")
    assert [t["title"] for t in _json.loads(p.read_text())] == ["a", "b"]
    assert list(p.parent.glob("*.tmp")) == [], "发布后不得残留 tmp"
    assert [t["title"] for t in todo_store.list_todos()] == ["a", "b"]


def test_todo_purge_stale_done_after_one_week(isolated_home):
    """完成超 1 周自动清理（用户 2026-11-03 定）；未完成与一周内的完成项保留。"""
    from ginno_runtime import paths
    import json as _json
    import time as _time

    now = _time.time()
    rows = [
        {"id": "old-done", "title": "旧完成", "done": True,
         "completed_at": now - 8 * 86400, "created": now - 9 * 86400},
        {"id": "fresh-done", "title": "新完成", "done": True,
         "completed_at": now - 2 * 86400, "created": now - 3 * 86400},
        {"id": "old-open", "title": "旧的未完成", "done": False,
         "completed_at": None, "created": now - 30 * 86400},
    ]
    paths.todos_path().write_text(_json.dumps(rows))
    removed = todo_store.purge_stale_done()
    assert removed == 1
    ids = [x["id"] for x in todo_store.list_todos()]
    assert ids == ["fresh-done", "old-open"]


def test_todo_cross_process_write_no_lost_update(isolated_home):
    """跨进程竞态（用户点名）：两个真子进程各自 read-modify-write 一次，
    flock 串行化后两条都在——旧版裸 write_text 会互相覆盖只剩一条。"""
    import subprocess
    import sys

    code = (
        "from ginno_runtime.todos import store as s; "
        "s.create_todo({'title': __import__('os').environ['TODO_TITLE']})"
    )
    envs = [{"TODO_TITLE": f"p{i}"} for i in range(2)]
    import os

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            env={**os.environ, **e},
            cwd="/",
        )
        for e in envs
    ]
    for p in procs:
        assert p.wait() == 0
    titles = sorted(x["title"] for x in todo_store.list_todos())
    assert titles == ["p0", "p1"]


# --------------------------- workflows --------------------------- #
def test_workflow_def_crud(isolated_home):
    wf = wf_store.create_def(
        {"name": "Deploy", "description": "d", "steps": [{"title": "build"}, {"title": "ship"}]}
    )
    assert wf["id"]
    assert len(wf["steps"]) == 2
    assert wf_store.get_def(wf["id"])["name"] == "Deploy"
    assert any(d["id"] == wf["id"] for d in wf_store.list_defs())
    assert wf_store.delete_def(wf["id"]) is True
    assert wf_store.get_def(wf["id"]) is None


def test_workflow_run_step_rollup(isolated_home):
    wf = wf_store.create_def({"name": "W", "steps": [{"title": "a"}, {"title": "b"}]})
    run = wf_store.create_run(wf)
    assert run["status"] == "running"
    assert all(s["status"] == "pending" for s in run["steps"])
    step_ids = [s["id"] for s in run["steps"]]

    wf_store.update_step(run["id"], step_ids[0], "done", "ok")
    run = wf_store.get_run(run["id"])
    assert run["status"] == "running"  # one step still pending

    wf_store.update_step(run["id"], step_ids[1], "done", "ok")
    run = wf_store.get_run(run["id"])
    assert run["status"] == "done"  # all steps complete


def test_workflow_seed(isolated_home):
    wf_store.ensure_seeded()
    wf = wf_store.get_def("pr-triage")
    assert wf is not None
    assert wf["id"] == "pr-triage"
    assert wf["version"] == 1 and wf["system"] is False
    # seed 的三个步骤都进了 DSL（legacy steps → nodes），顺序保留
    assert [s["title"] for s in wf["steps"]] == [
        "List open PRs", "Review each PR", "Summarise findings",
    ]
    assert [s["id"] for s in wf["steps"]] == ["s1", "s2", "s3"]
    assert len(wf["dsl"]["nodes"]) == 3
    # 幂等：重复 seed 不覆盖用户已有定义、不抛、不产生第二份
    wf_store.update_def("pr-triage", {"name": "Mine"})
    wf_store.ensure_seeded()
    assert wf_store.get_def("pr-triage")["name"] == "Mine"
    with pytest.raises(ValueError, match="already exists"):
        wf_store.create_def({"id": "pr-triage", "steps": [{"title": "x"}]})


# --------------------------- artifacts --------------------------- #
def test_artifact_add_and_dedup(isolated_home):
    a1 = art_store.add_artifact("default", "file", "notes.md", "/v/notes.md")
    a2 = art_store.add_artifact("default", "file", "notes.md", "/v/notes.md")
    assert a1["id"] == a2["id"]  # de-duped by (kind, ref)
    assert len(art_store.list_artifacts("default")) == 1


def test_artifact_list_sorted_desc(isolated_home):
    art_store.add_artifact("default", "file", "a.md", "a")
    art_store.add_artifact("default", "doc", "b.md", "b")
    items = art_store.list_artifacts("default")
    assert items[0]["created"] >= items[-1]["created"]
    assert len(items) == 2


def test_artifact_delete(isolated_home):
    a = art_store.add_artifact("default", "file", "notes.md", "/v/notes.md")
    b = art_store.add_artifact("default", "doc", "plan.md", "/v/plan.md")
    assert art_store.delete_artifact("default", a["id"]) is True
    # foolproof: re-deleting, empty ids, and unknown ids never touch anything
    assert art_store.delete_artifact("default", a["id"]) is False
    assert art_store.delete_artifact("default", "") is False
    assert art_store.delete_artifact("default", "nope") is False
    assert [it["id"] for it in art_store.list_artifacts("default")] == [b["id"]]
    assert art_store.delete_artifact("default", b["id"]) is True
    assert art_store.list_artifacts("default") == []


def test_artifact_delete_scoped_to_slug(isolated_home):
    a = art_store.add_artifact("default", "file", "x.md", "/v/x.md")
    assert art_store.delete_artifact("other", a["id"]) is False
    assert len(art_store.list_artifacts("default")) == 1


def test_artifact_get_and_update(isolated_home):
    a = art_store.add_artifact("default", "file", "report.xlsx", "/v/report.xlsx")
    assert art_store.get_artifact("default", a["id"])["name"] == "report.xlsx"
    assert art_store.get_artifact("default", "") is None
    assert art_store.get_artifact("default", "nope") is None

    # whitelist applies; system fields are immune
    upd = art_store.update_artifact(
        "default",
        a["id"],
        {"name": "Q3 Report", "schema": "[Sheet1] 3行×2列", "id": "hax", "created": 0},
    )
    assert upd["name"] == "Q3 Report"
    assert upd["schema"] == "[Sheet1] 3行×2列"
    assert upd["id"] == a["id"] and upd["created"] == a["created"]

    # blank name rejects the WHOLE patch (nothing half-applied)
    assert art_store.update_artifact("default", a["id"], {"name": "  ", "kind": "link"}) is None
    assert art_store.get_artifact("default", a["id"])["kind"] == "file"

    assert art_store.update_artifact("default", "nope", {"name": "x"}) is None
    # edits are persisted (file-backed, re-read from disk)
    assert art_store.get_artifact("default", a["id"])["name"] == "Q3 Report"


def test_artifact_list_session_filter(isolated_home):
    art_store.add_artifact("default", "file", "s1.xlsx", "/v/s1.xlsx", session_id="s1")
    art_store.add_artifact("default", "file", "s2.xlsx", "/v/s2.xlsx", session_id="s2")
    art_store.add_artifact("default", "link", "naked", "https://x")  # no session_id

    all_items = art_store.list_artifacts("default")
    assert len(all_items) == 3  # None → unscoped (back-compat)
    s1 = art_store.list_artifacts("default", session_id="s1")
    assert [a["name"] for a in s1] == ["s1.xlsx"]
    s2 = art_store.list_artifacts("default", session_id="s2")
    assert [a["name"] for a in s2] == ["s2.xlsx"]
    # the session_id=None row is invisible to any scoped query
    assert art_store.list_artifacts("default", session_id="s3") == []


def test_artifact_set_ref_in_place(isolated_home):
    a = art_store.add_artifact("default", "file", "r.csv", "/old/r.csv", session_id="s1")
    upd = art_store.set_ref("default", a["id"], "/new/r.csv")
    assert upd["ref"] == "/new/r.csv"
    assert art_store.get_artifact("default", a["id"])["ref"] == "/new/r.csv"
    # in-place: still exactly one record (no dedupe-key duplicate)
    assert len(art_store.list_artifacts("default")) == 1
    assert art_store.set_ref("default", "nope", "/x") is None
    assert art_store.set_ref("default", "", "/x") is None
