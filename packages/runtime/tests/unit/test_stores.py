"""Unit tests for the file-backed stores: workflows, artifacts."""

from __future__ import annotations

import pytest

from ginno_runtime import artifacts as art_store
from ginno_runtime import workflows as wf_store

pytestmark = pytest.mark.unit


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


def test_image_delivery_versions_and_legacy(isolated_home, tmp_path):
    icon = tmp_path / 'dist/ginno-runtime/_internal/extension_src/icons/128.png'
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b'first')
    args = ('default', 'image', icon.name, str(icon))
    first = art_store.add_artifact(*args, 'one', automatic=True)
    assert art_store.add_artifact(*args, 'one', automatic=True) == first
    assert art_store.add_artifact(*args, 'two', automatic=True)['id'] != first['id']
    icon.write_bytes(b'second')
    second = art_store.add_artifact(*args, 'one', automatic=True)
    assert second['version'] != first['version']
    assert art_store.add_artifact(*args, 'one')['id'] == second['id']
    assert art_store.add_artifact(*args, 'one', automatic=True)['source'] == 'explicit'
    current, previous = art_store.list_artifacts('default', 'one')
    assert current['source'] == 'explicit' and previous['previous']
    assert icon.read_bytes() == b'second'
    from ginno_runtime.artifacts import store

    store._write('default', [
        {'kind': 'image', 'ref': str(icon)}, {'kind': 'file', 'ref': str(icon)},
        {'kind': 'image', 'ref': '/target/extension_src/icons/128.png'},
    ])
    assert [a.get('source') for a in store.list_artifacts('default')] == ['build', None, None]
