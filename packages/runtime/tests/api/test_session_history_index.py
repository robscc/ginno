"""Persistent history display index: parity, incremental updates, fallback."""

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import history_index
from ginno_runtime.checkpointer import FileCheckpointer, remove_checkpoint_files
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api


def _session(client, patch_build_model, workspace):
    patch_build_model(script(text="ok"))
    return client.post("/api/sessions", json={
        "project_slug": "default", "workspace": str(workspace), "agent_id": "dev",
    }).json()["id"]


def _save(sid, messages):
    return FileCheckpointer("default").put(
        {"configurable": {"thread_id": sid}},
        {
            "v": 4, "id": str(uuid.uuid4()), "ts": datetime.now(timezone.utc).isoformat(),
            "channel_values": {"messages": messages}, "channel_versions": {"messages": 1},
            "versions_seen": {}, "updated_channels": ["messages"],
        },
        {"source": "loop", "step": 1, "parents": {}}, {"messages": 1},
    )


def _turn(i, body="[exit 0]\n" + "output fragment\n" * 20, tool=True):
    messages = [HumanMessage(id=f"u-{i}", content=f"Question {i}")]
    if tool:
        messages.extend([
            AIMessage(id=f"tool-{i}", content="", tool_calls=[{
                "name": "bash", "args": {"command": f"printf fixture {i}"}, "id": f"call-{i}",
            }]),
            ToolMessage(id=f"result-{i}", tool_call_id=f"call-{i}", content=body),
        ])
    return [*messages, AIMessage(id=f"a-{i}", content=f"Answer {i}")]


def _ids(rows):
    return [row["id"] for row in rows]


def _history(client, sid, **params):
    return client.get(f"/api/sessions/{sid}/history", params=params).json()


def _original(monkeypatch, client, sid, **params):
    monkeypatch.setenv("GINNO_HISTORY_INDEX", "0")
    try:
        return _history(client, sid, **params)
    finally:
        monkeypatch.setenv("GINNO_HISTORY_INDEX", "1")


def test_index_parity_paging_refresh_target_tool_detail_and_restart(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(8) for m in _turn(i)]
    messages.append(HumanMessage(content="Nameless question"))
    messages.append(AIMessage(content="Nameless answer"))
    _save(sid, messages)

    page = _history(client, sid, turns=2)
    original = _original(monkeypatch, client, sid, turns=2)
    assert page == original
    assert page["page"]["mode"] == "replace"
    assert page["page"]["before"]
    assert _ids(page["messages"])[:2] == ["u-7", "tool-7"]
    assert _ids(page["messages"])[2:] == _ids(original["messages"])[2:]

    # Backward paging must match the original path page by page.
    params = {"turns": 2, "before": page["page"]["before"], "revision": page["page"]["revision"]}
    previous = _history(client, sid, **params)
    assert previous == _original(monkeypatch, client, sid, **params)
    assert previous["page"]["mode"] == "prepend"

    # Refresh + target locate.
    refreshed = _history(client, sid, turns=2, refresh=page["page"]["tail"])
    assert refreshed == _original(monkeypatch, client, sid, turns=2, refresh=page["page"]["tail"])
    target = _history(client, sid, turns=2, target="result-3")
    assert target == _original(monkeypatch, client, sid, turns=2, target="result-3")
    assert target["page"]["target"]["id"] == "tool-3"

    # Tool detail body + diff shape.
    block = page["messages"][1]["blocks"][0]
    key = block["detail"]["key"]
    detail = client.get(f"/api/sessions/{sid}/history/tools/{key}").json()
    assert detail["content"].startswith("[exit 0]")
    assert detail == _original_tool(client, sid, key, monkeypatch)

    # Simulate a fresh process: drop every in-memory checkpoint/index cache and
    # make a full checkpoint read fail. The persistent index must still serve.
    history_index._META_CACHE.clear()
    FileCheckpointer._HOT.clear()
    FileCheckpointer._TUPLE_CACHE.clear()
    monkeypatch.setattr(FileCheckpointer, "aget_tuple", _boom)
    monkeypatch.setattr(FileCheckpointer, "get_tuple", _boom)
    import ginno_runtime.api.messages_ui as messages_ui

    monkeypatch.setattr(messages_ui, "_messages_to_ui", _boom)
    assert _history(client, sid, turns=2) == page
    assert client.get(f"/api/sessions/{sid}/history/tools/{key}").json() == detail


def _original_tool(client, sid, key, monkeypatch):
    monkeypatch.setenv("GINNO_HISTORY_INDEX", "0")
    try:
        return client.get(f"/api/sessions/{sid}/history/tools/{key}").json()
    finally:
        monkeypatch.setenv("GINNO_HISTORY_INDEX", "1")


def _boom(*args, **kwargs):
    raise AssertionError("indexed fast path must not touch the full checkpoint/projection")


def test_incremental_append_projects_only_tail_and_matches_original(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(6) for m in _turn(i)]
    _save(sid, messages)
    first = _history(client, sid, turns=2)
    assert first["page"]["revision"]

    import ginno_runtime.api.messages_ui as messages_ui

    calls = []
    real = messages_ui._messages_to_ui

    def counting(msgs, *args, **kwargs):
        calls.append(len(msgs))
        return real(msgs, *args, **kwargs)

    monkeypatch.setattr(messages_ui, "_messages_to_ui", counting)
    # Append a new turn: only the appended messages should be projected.
    new_turn = _turn(6)
    _save(sid, [*messages, *new_turn])
    after_new_turn = _history(client, sid, turns=2)
    assert calls == [len(new_turn)]
    assert _ids(after_new_turn["messages"])[-2:] == ["u-6", "tool-6"]
    assert after_new_turn == _original(monkeypatch, client, sid, turns=2)

    # Append a tool step inside the existing tail turn: only that tail turn
    # (not all 7 turns) is re-projected.
    calls.clear()
    partial = [*messages, *_turn(6)[:2]]  # human + assistant tool call (no result yet)
    _save(sid, partial)
    mid = _history(client, sid, turns=2)
    assert mid == _original(monkeypatch, client, sid, turns=2)
    calls.clear()
    completed = [*partial, *_turn(6)[2:]]
    _save(sid, completed)
    done = _history(client, sid, turns=2)
    assert done == _original(monkeypatch, client, sid, turns=2)
    assert calls == [4]  # the current turn only (human + tool call + result + answer)
    block = done["messages"][-1]["blocks"][0]
    key = block["detail"]["key"]
    detail = client.get(f"/api/sessions/{sid}/history/tools/{key}").json()
    assert detail["content"].startswith("[exit 0]")


def test_rewrite_compaction_rollback_and_same_id_edit_rebuild(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(6) for m in _turn(i)]
    first_cp = _save(sid, messages)["configurable"]["checkpoint_id"]
    base = _history(client, sid, turns=2)
    assert base == _original(monkeypatch, client, sid, turns=2)

    # Same-ID rewrite with different body (same length) must invalidate.
    rewritten = [*messages]
    rewritten[-2] = ToolMessage(
        id="result-5", tool_call_id="call-5", content="[exit 0]\n" + "changed fragment\n" * 20,
    )
    _save(sid, rewritten)
    changed = _history(client, sid, turns=2)
    assert changed == _original(monkeypatch, client, sid, turns=2)
    assert changed["page"]["revision"] != base["page"]["revision"]

    # Compaction drops the prefix and adds a notice-like replacement.
    compacted = [*_turn(4), *_turn(5)]
    _save(sid, compacted)
    comp = _history(client, sid, turns=2)
    assert comp == _original(monkeypatch, client, sid, turns=2)
    assert _ids(comp["messages"]) == ["u-4", "tool-4", "u-5", "tool-5"]

    # Rollback (truncate event) to the first checkpoint.
    cp = FileCheckpointer("default")
    assert cp.truncate_to(sid, first_cp)
    rolled = _history(client, sid, turns=2)
    assert rolled == _original(monkeypatch, client, sid, turns=2)
    assert _ids(rolled["messages"])[-2:] == ["u-5", "tool-5"]


def test_session_isolation_delete_corrupt_and_missing_index(
    client, patch_build_model, tmp_path, monkeypatch,
):
    one = _session(client, patch_build_model, tmp_path)
    two = _session(client, patch_build_model, tmp_path)
    _save(one, [m for i in range(3) for m in _turn(i)])
    _save(two, [m for i in range(2) for m in _turn(i)])
    p1 = _history(client, one, turns=1)
    p2 = _history(client, two, turns=1)
    key1 = p1["messages"][1]["blocks"][0]["detail"]["key"]
    assert client.get(f"/api/sessions/{two}/history/tools/{key1}").status_code == 404
    assert _ids(p2["messages"])[-2:] == ["u-1", "tool-1"]

    # Delete removes derived rows for that session only.
    remove_checkpoint_files("default", one)
    assert history_index._load_meta("default", one) is None
    assert history_index._load_meta("default", two) is not None
    assert _history(client, two, turns=1) == p2

    # Missing index file → rebuild transparently.
    history_index._reset_db()
    assert _history(client, two, turns=1) == p2

    # Corrupt index database → reset and rebuild.
    db = history_index._db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a sqlite database at all")
    rebuilt = _history(client, two, turns=1)
    assert rebuilt == p2

    # A failed index write must still return the original response.
    monkeypatch.setattr(history_index, "_store_full", lambda *a, **k: False)
    history_index._reset_db()
    fallback = _history(client, two, turns=1)
    assert fallback == p2


def test_display_dependency_changes_rebuild_and_match_original(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, [m for i in range(3) for m in _turn(i)])
    before = _history(client, sid, turns=1)
    assert before == _original(monkeypatch, client, sid, turns=1)

    # turns.jsonl is an external display dependency (turn_meta block).
    turns_file = tmp_path / "unused"
    from ginno_runtime import paths

    tf = paths.session_files_dir("default", sid) / "turns.jsonl"
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.write_text(json.dumps({
        "message_id": "a-2", "elapsed_s": 1.25, "input_tokens": 10,
        "output_tokens": 5, "context_tokens": 15,
    }) + "\n", encoding="utf-8")
    after = _history(client, sid, turns=1)
    assert after == _original(monkeypatch, client, sid, turns=1)
    assert any(b.get("kind") == "turn_meta" for b in after["messages"][-1]["blocks"])


def test_concurrent_build_is_coalesced(client, patch_build_model, tmp_path, monkeypatch):
    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, [m for i in range(3) for m in _turn(i)])
    history_index._reset_db()
    real_build = history_index._build_full_locked
    calls = []
    lock = threading.Lock()

    def counting(*args, **kwargs):
        with lock:
            calls.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(history_index, "_build_full_locked", counting)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: history_index.serve_history("default", sid, turns=1, before=None, refresh=None,
                                                   coverage=None, revision=None, target=None),
            range(4),
        ))
    assert len(calls) == 1
    assert all(r is not None and r["messages"] for r in results)
    assert results[0] == results[1] == results[2] == results[3]


def _save_channels(sid, messages, attached_files=None, extra=None):
    values = {"messages": messages}
    if attached_files is not None:
        values["attached_files"] = attached_files
    if extra:
        values.update(extra)
    return FileCheckpointer("default").put(
        {"configurable": {"thread_id": sid}},
        {
            "v": 4, "id": str(uuid.uuid4()), "ts": datetime.now(timezone.utc).isoformat(),
            "channel_values": values, "channel_versions": {"messages": 1},
            "versions_seen": {}, "updated_channels": list(values),
        },
        {"source": "loop", "step": 1, "parents": {}}, {"messages": 1},
    )


def test_attached_files_meta_error_and_context_activity_changes_match_original(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(3) for m in _turn(i)]
    _save_channels(sid, messages, attached_files=[{
        "id": "f-1", "name": "report.pdf", "path": "/tmp/report.pdf", "kind": "pdf",
    }])
    before = _history(client, sid, turns=3)
    assert before == _original(monkeypatch, client, sid, turns=3)
    assert any(b.get("kind") == "file" for b in before["messages"][0]["blocks"])

    # Changing attached_files on a delta checkpoint must rebuild (first bubble).
    _save_channels(sid, messages, attached_files=[{
        "id": "f-2", "name": "other.md", "path": "/tmp/other.md", "kind": "markdown",
    }])
    after_files = _history(client, sid, turns=3)
    assert after_files == _original(monkeypatch, client, sid, turns=3)
    assert any(b.get("name") == "other.md" for b in after_files["messages"][0]["blocks"])

    # last_error is a meta display dependency; revision/response follow it
    # without rebuilding the rows.
    from ginno_runtime.session_meta import _session_meta_patch

    _session_meta_patch("default", sid, {"last_error": {"message": "boom", "code": 500}})
    after_error = _history(client, sid, turns=3)
    assert after_error == _original(monkeypatch, client, sid, turns=3)
    assert after_error["last_error"] == {"message": "boom", "code": 500}
    assert after_error["page"]["revision"] != after_files["page"]["revision"]

    # context_activity file rows merge with the stored legacy snapshot.
    from ginno_runtime import paths

    af = paths.project_sessions_dir("default") / "_context_activity" / f"{sid}.json"
    af.parent.mkdir(parents=True, exist_ok=True)
    af.write_text(json.dumps([{
        "id": "activity-1", "kind": "memory", "at": 1.0,
    }]), encoding="utf-8")
    after_activity = _history(client, sid, turns=3)
    assert after_activity == _original(monkeypatch, client, sid, turns=3)
    assert [row["id"] for row in after_activity["context_activity"]] == ["activity-1"]


def test_incremental_subagent_result_tail_keeps_turn_attribution(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(2) for m in _turn(i)]
    _save(sid, messages)
    base = _history(client, sid, turns=2)
    assert base == _original(monkeypatch, client, sid, turns=2)

    extra = [
        HumanMessage(
            content='<ginno_worker_result session="child-1" goal="g">done</ginno_worker_result>',
            additional_kwargs={"ginno_subagent_result": "child-1"},
        ),
        AIMessage(content="Subagent report received", id="subagent-answer"),
    ]
    _save(sid, [*messages, *extra])
    after = _history(client, sid, turns=2)
    assert after == _original(monkeypatch, client, sid, turns=2)
    # The subagent bubble has no visible user row; its turnId follows the
    # prefix's last user row exactly like the full projection.
    assert after["messages"][-1].get("turnId") == base["messages"][-1].get("turnId")


def test_index_param_omits_activity_and_matches_original(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, [m for i in range(3) for m in _turn(i)])
    _history(client, sid, turns=2)
    indexed = _history(client, sid, turns=2, index=True)
    original = _original(monkeypatch, client, sid, turns=2, index=True)
    assert indexed == original
    assert "context_activity" not in indexed
    # Full index=true (search) remains on the original contract path.
    full_index = _history(client, sid, index=True)
    assert full_index == _original(monkeypatch, client, sid, index=True)
    assert full_index["revision"] == indexed["page"]["revision"]


def test_preview_image_diff_question_parity(client, patch_build_model, tmp_path, monkeypatch):
    sid = _session(client, patch_build_model, tmp_path)
    from ginno_runtime.files.images import encode_images_marker

    path = tmp_path / "graph.png"
    path.write_bytes(b"synthetic png")
    marker = encode_images_marker([str(path)])
    diagram = "```mermaid\ngraph TD\n  A --> B\n```"
    _save(sid, [
        HumanMessage(id="user", content="Plot this"),
        AIMessage(id="assistant", content="", tool_calls=[
            {"name": "bash", "args": {"command": "plot"}, "id": "plot"},
            {"name": "edit_file", "args": {"path": "x.py", "old": "a\n", "new": "b\n"}, "id": "edit"},
            {"name": "ask_user", "args": {"question": "Ok?", "options": ["yes", "no"]}, "id": "question"},
        ]),
        ToolMessage(id="plot-result", tool_call_id="plot", content="[exit 0]\nfigure\n" + marker),
        ToolMessage(id="edit-result", tool_call_id="edit", content="Edited."),
        AIMessage(id="last-step", content=diagram,
                  additional_kwargs={"ginno_images": [str(path)]}),
    ])
    result = _history(client, sid, turns=1, target="edit-result")
    assert result == _original(monkeypatch, client, sid, turns=1, target="edit-result")
    blocks = result["messages"][1]["blocks"]
    key = next(b["detail"]["key"] for b in blocks if b.get("kind") == "tool" and b.get("detail"))
    assert client.get(f"/api/sessions/{sid}/history/tools/{key}").json() == _original_tool(
        client, sid, key, monkeypatch,
    )


def test_persistent_index_serves_from_fresh_process_without_checkpoint(
    client, patch_build_model, tmp_path,
):
    import os
    import subprocess
    import sys

    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, [m for i in range(3) for m in _turn(i)])
    page = _history(client, sid, turns=1)
    key = page["messages"][-1]["blocks"][0]["detail"]["key"]
    script = r"""
import json, sys
from ginno_runtime import history_index
from ginno_runtime.checkpointer import FileCheckpointer

def boom(*args, **kwargs):
    raise AssertionError("checkpoint must not be read")

FileCheckpointer.get_tuple = boom
FileCheckpointer.aget_tuple = boom
sid, key = sys.argv[1], sys.argv[2]
page = history_index.serve_history("default", sid, turns=1, before=None, refresh=None,
                                   coverage=None, revision=None, target=None)
assert page and page["messages"]
detail = history_index.serve_tool("default", sid, key)
assert detail and detail["content"].startswith("[exit 0]")
print(json.dumps({"revision": page["page"]["revision"], "ids": [r["id"] for r in page["messages"]]}))
"""
    env = {**os.environ, "GINNO_HOME": os.environ["GINNO_HOME"]}
    out = subprocess.run(
        [sys.executable, "-c", script, sid, key], env=env, capture_output=True, text=True,
        timeout=60, check=True,
    )
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["revision"] == page["page"]["revision"]
    assert result["ids"] == _ids(page["messages"])


def test_tool_disclosure_delta_updates_summary(client, patch_build_model, tmp_path, monkeypatch):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(2) for m in _turn(i)]
    _save_channels(sid, messages, extra={"tool_disclosure": {"summary": {"count": 1}}})
    before = _history(client, sid, turns=1)
    assert before == _original(monkeypatch, client, sid, turns=1)
    assert before["tool_disclosure"] == {"count": 1}

    _save_channels(sid, messages, extra={"tool_disclosure": {"summary": {"count": 2}}})
    after = _history(client, sid, turns=1)
    assert after == _original(monkeypatch, client, sid, turns=1)
    assert after["tool_disclosure"] == {"count": 2}


def test_incremental_legacy_activity_change_falls_back_to_full(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    messages = [m for i in range(2) for m in _turn(i)]
    _save(sid, messages)
    _history(client, sid, turns=1)
    from ginno_runtime.world_state import UPDATE_MSG_PREFIX

    update = HumanMessage(
        id="update-1",
        content=UPDATE_MSG_PREFIX + "- Skills 已更新",
        additional_kwargs={"ginno_context_activity_turn_id": "t-1"},
    )
    _save(sid, [*messages, update, AIMessage(id="update-answer", content="ok")])
    after = _history(client, sid, turns=1)
    assert after == _original(monkeypatch, client, sid, turns=1)


def test_microcompact_notice_revision_and_incremental_parity(
    client, patch_build_model, tmp_path, monkeypatch,
):
    sid = _session(client, patch_build_model, tmp_path)
    from ginno_runtime.world_state import SUMMARY_MSG_PREFIX

    notice = HumanMessage(
        id="microcompact:notice", content=SUMMARY_MSG_PREFIX + "\nsummary body",
    )
    messages = [notice, *[m for i in range(3) for m in _turn(i)]]
    _save(sid, messages)
    page = _history(client, sid, turns=2)
    assert page == _original(monkeypatch, client, sid, turns=2)
    assert page["page"]["notice"]["id"] == "microcompact:notice"
    before = _history(client, sid, turns=1, before=page["page"]["before"], revision=page["page"]["revision"])
    assert before == _original(
        monkeypatch, client, sid, turns=1, before=page["page"]["before"],
        revision=page["page"]["revision"],
    )
    _save(sid, [*messages, *_turn(3)])
    after = _history(client, sid, turns=2)
    assert after == _original(monkeypatch, client, sid, turns=2)
    assert after["page"]["notice"]["id"] == "microcompact:notice"


def test_segmented_history_page_and_append(client, patch_build_model, tmp_path, monkeypatch):
    from ginno_runtime.checkpoint_segment import apply_segment, plan_segment, read_seg_header
    from ginno_runtime.checkpointer import existing_checkpoint_path

    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, _turn(99))
    messages = [msg for i in range(6) for msg in _turn(i)]
    _save(sid, messages)  # rewrite creates a second full anchor
    first = _history(client, sid, turns=2)
    path = existing_checkpoint_path("default", sid)
    plan = plan_segment(path, keep_mb=0.001)
    assert plan is not None and plan.archive_bytes > 0
    result = apply_segment(plan, backup="first")
    assert result["archive"] in read_seg_header(path)["archives"]
    assert _history(client, sid, turns=2) == first
    params = {"turns": 2, "before": first["page"]["before"], "revision": first["page"]["revision"]}
    previous = _history(client, sid, **params)
    assert previous["page"]["mode"] == "prepend"
    assert previous == _original(monkeypatch, client, sid, **params)
    _save(sid, [*messages, *_turn(6)])
    updated = _history(client, sid, turns=2)
    assert _ids(updated["messages"])[-2:] == ["u-6", "tool-6"]
    assert updated == _original(monkeypatch, client, sid, turns=2)


def test_recovery_rewind_outside_tail_before_rerun(
    client, patch_build_model, tmp_path, monkeypatch
):
    from ginno_runtime import checkpointer

    sid = _session(client, patch_build_model, tmp_path)
    first = _save(sid, [*_turn(0), *_turn(1)])["configurable"]["checkpoint_id"]
    expected = _history(client, sid, turns=1)
    _save(sid, _turn(2))
    _save(sid, _turn(3))
    cp = FileCheckpointer("default")
    assert cp.truncate_to(sid, first)
    path = checkpointer.checkpoint_path("default", sid)
    lines = path.read_bytes().split(b"\n")
    monkeypatch.setattr(checkpointer, "_TAIL_WINDOW_MIN_B", len(b"\n".join(lines[-3:])) + 10)
    assert _history(client, sid, turns=1) == expected
    assert history_index._load_meta("default", sid)["checkpoint_id"] == first
    params = {
        "turns": 1,
        "before": expected["page"]["before"],
        "revision": expected["page"]["revision"],
    }
    assert _ids(_history(client, sid, **params)["messages"])[0] == "u-0"


def test_recovery_append_during_index_build(client, patch_build_model, tmp_path, monkeypatch):
    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, _turn(0))
    original = FileCheckpointer.get_tuple
    appended = []

    def read_then_append(self, config):
        result = original(self, config)
        if not appended and config["configurable"]["thread_id"] == sid:
            appended.append(_save(sid, [*_turn(0), *_turn(1)])["configurable"]["checkpoint_id"])
        return result

    monkeypatch.setattr(FileCheckpointer, "get_tuple", read_then_append)
    page = _history(client, sid, turns=1)
    assert _ids(page["messages"])[0] == "u-1"
    assert history_index._load_meta("default", sid)["checkpoint_id"] == appended[0]
    assert page == _original(monkeypatch, client, sid, turns=1)


def test_recovery_stale_v2_index_after_archived_rewind(client, patch_build_model, tmp_path):
    from ginno_runtime.checkpoint_segment import apply_segment, plan_segment
    from ginno_runtime.checkpointer import checkpoint_path

    sid = _session(client, patch_build_model, tmp_path)
    first = _save(sid, _turn(0))["configurable"]["checkpoint_id"]
    _save(sid, _turn(1))
    path = checkpoint_path("default", sid)
    plan = plan_segment(path, keep_mb=0.001)
    assert plan and plan.archive_bytes > 0
    apply_segment(plan, backup="first")
    assert _ids(_history(client, sid, turns=1)["messages"])[0] == "u-1"
    stale = dict(history_index._load_meta("default", sid))
    assert FileCheckpointer("default").truncate_to(sid, first)
    # Previous readers could store the discarded turn under the post-rewind signature.
    stale.update(format=2, source=history_index._source_sig(path), indexed_size=path.stat().st_size)
    assert history_index._store_meta_only("default", sid, stale)
    assert _ids(_history(client, sid, turns=1)["messages"])[0] == "u-0"
    assert history_index._load_meta("default", sid)["checkpoint_id"] == first


def test_bundle_anchor_rebuilds_old_image_rows(client, patch_build_model, tmp_path, monkeypatch):
    from ginno_runtime import history_index, history_index_db
    from ginno_runtime.files import images

    sid = _session(client, patch_build_model, tmp_path)
    icon = tmp_path / 'Ginno.app/Contents/Resources/resources/runtime/_internal/extension_src/icons/128.png'
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b'icon')
    chart = tmp_path / 'dist/ginno-runtime/_internal/figures/128.png'
    chart.parent.mkdir(parents=True)
    chart.write_bytes(b'chart')
    _save(sid, [HumanMessage(content='build'), AIMessage(content='done', additional_kwargs={
        'ginno_images': [str(icon), str(chart)],
    })])
    with monkeypatch.context() as old:
        old.setattr(history_index, 'FORMAT', 3)
        old.setattr(history_index_db, 'FORMAT', 3)
        old.setattr(images, 'is_bundled_image', lambda _: False)
        blocks = _history(client, sid, turns=1)['messages'][-1]['blocks']
        assert len([b for b in blocks if b['kind'] == 'image']) == 2
    history_index_db._cache_drop('default', sid)
    blocks = _history(client, sid, turns=1)['messages'][-1]['blocks']
    assert len([b for b in blocks if b['kind'] == 'image']) == 1
