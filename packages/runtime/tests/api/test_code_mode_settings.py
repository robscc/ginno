"""Code Mode preference and its snapshot at desktop session creation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import context_folders, paths, schedule_store, server_shared, settings_store
from ginno_runtime.api.sessions import _base, crud, relations
from ginno_runtime.api.stream import turn
from ginno_runtime.checkpointer import CODE_MODE_TURN_KEY
from ginno_runtime.code_mode import runner
from ginno_runtime.session_meta import _find_meta, _session_meta_upsert
from ginno_runtime.testing.fake_model import ScriptedChatModel, script

pytestmark = pytest.mark.api

_URL = "/api/settings/experiments/code-mode"


def _state(enabled, revision, *, available=True):
    return {
        "enabled": enabled,
        "revision": revision,
        "available": available,
        "reason": None if available else "executor_unavailable",
        "appliesTo": "next_turn",
    }


@pytest.fixture(autouse=True)
def executor_available(monkeypatch):
    capability = SimpleNamespace(available=True)
    monkeypatch.setattr(runner, "executor_available", lambda: capability.available)
    return capability


def _patch(client, enabled, revision):
    return client.patch(_URL, json={"enabled": enabled, "ifRevision": revision})


def test_preference_default_cas_and_idempotency(client, monkeypatch):
    assert "code_mode" not in client.get("/api/settings").json()
    assert client.get(_URL).json() == _state(False, 0)

    writes = []
    write = settings_store._atomic_write_locked

    def record(settings):
        writes.append(settings["code_mode"])
        write(settings)

    monkeypatch.setattr(settings_store, "_atomic_write_locked", record)
    assert _patch(client, True, 0).json() == _state(True, 1)
    assert _patch(client, True, 0).json() == _state(True, 1)
    conflict = _patch(client, False, 0)
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "revision_conflict"
    assert conflict.json()["current"] == _state(True, 1)
    assert writes == [{"enabled": True, "revision": 1}]
    assert client.get(_URL).json() == _state(True, 1)


@pytest.mark.parametrize("stale_value", [False, True])
def test_old_whole_settings_put_preserves_experiment(client, stale_value):
    if stale_value:
        assert _patch(client, True, 0).json() == _state(True, 1)
        assert _patch(client, False, 1).json() == _state(False, 2)
    old = client.get("/api/settings").json()
    revision = 2 if stale_value else 0
    assert _patch(client, True, revision).json() == _state(True, revision + 1)
    response = client.put("/api/settings", json={**old, "language": "zh-CN"})
    assert response.status_code == 200
    assert client.get("/api/settings").json()["language"] == "zh-CN"
    assert client.get(_URL).json() == _state(True, revision + 1)


def test_unavailable_blocks_enable_but_allows_disable(client, executor_available):
    executor_available.available = False
    assert client.get(_URL).json() == _state(False, 0, available=False)
    response = _patch(client, True, 0)
    assert response.status_code == 503
    assert response.json()["error"] == "executor_unavailable"
    assert client.get(_URL).json() == _state(False, 0, available=False)
    executor_available.available = True
    assert _patch(client, True, 0).json() == _state(True, 1)
    executor_available.available = False
    assert _patch(client, True, 0).json() == _state(True, 1, available=False)
    assert _patch(client, False, 1).json() == _state(False, 2, available=False)


@pytest.mark.parametrize("body", [
    {"enabled": "true", "ifRevision": 0},
    {"enabled": 1, "ifRevision": 0},
    {"enabled": True, "ifRevision": True},
    {"enabled": True, "ifRevision": 0.0},
    {"enabled": True, "ifRevision": -1},
    {"enabled": True},
    {"enabled": True, "ifRevision": 0, "extra": 0},
])
def test_preference_rejects_invalid_requests(client, body):
    assert client.patch(_URL, json=body).status_code == 422
    assert client.get(_URL).json() == _state(False, 0)


@pytest.mark.parametrize("raw", [b'{"code_mode":', b'\xff'])
def test_preference_corrupt_settings_recovery(client, raw):
    path = paths.settings_path()
    path.write_bytes(raw)
    for response in (client.get(_URL), _patch(client, True, 0)):
        assert response.status_code == 409
        assert response.json()["error"] == "settings_corrupt"
        assert response.json()["recovery"]["backup"] == "POST /api/settings/backup"
    assert path.read_bytes() == raw


def test_preference_write_failure_keeps_last_value(client, monkeypatch):
    assert _patch(client, True, 0).json() == _state(True, 1)

    def fail(settings):
        raise settings_store.SettingsWriteError("test failure")

    monkeypatch.setattr(settings_store, "_atomic_write_locked", fail)
    response = _patch(client, False, 1)
    assert response.status_code == 500
    assert response.json()["error"] == "write_failed"
    assert client.get(_URL).json() == _state(True, 1)


def _create(client, **overrides):
    response = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": "", "agent_id": "dev", **overrides,
    })
    assert response.status_code == 200
    assert response.json()["ok"] is True
    return response.json()["id"]


@pytest.fixture
def graph_builds(monkeypatch, patch_build_model):
    patch_build_model(ScriptedChatModel(scripts=[script(text="ok")]))
    builds = []

    def instrument(module):
        build = module.build_graph

        def record(**kwargs):
            graph = build(**kwargs)
            enabled = kwargs["code_mode_enabled"]
            assert ("code_mode_batch" in graph.nodes) is enabled
            builds.append((module, enabled, graph))
            return graph

        monkeypatch.setattr(module, "build_graph", record)

    for module in (crud, _base, relations, turn):
        instrument(module)
    return builds


def test_sessions_keep_creation_preference_on_restore_and_rebuild(client, graph_builds, tmp_path):
    off_before = _create(client)
    legacy, slug = _find_meta(off_before)
    legacy.pop("code_mode_enabled")
    _session_meta_upsert(slug, legacy)
    assert _patch(client, True, 0).json() == _state(True, 1)
    on = _create(client)
    # Legacy sessions remain off even when first loaded with the default on.
    server_shared._SESSIONS.pop(off_before)
    assert _base._ensure_session(off_before)["code_mode_enabled"] is False
    assert graph_builds[-1][0:2] == (_base, False)
    assert _patch(client, False, 1).json() == _state(False, 2)
    off_after = _create(client)
    assert [(module, enabled) for module, enabled, _ in graph_builds] == [
        (crud, False), (crud, True), (_base, False), (crud, False),
    ]

    mount_path = tmp_path / "mount"
    mount_path.mkdir()
    folder_id = context_folders.add_folder(str(mount_path))["id"]
    for sid, enabled in ((off_before, False), (on, True), (off_after, False)):
        if sid != off_before:
            assert _find_meta(sid)[0]["code_mode_enabled"] is enabled
        server_shared._SESSIONS.pop(sid)
        session = _base._ensure_session(sid)
        assert graph_builds[-1] == (_base, enabled, session["graph"])
        response = client.put(f"/api/sessions/{sid}/context", json={
            "folder_ids": [folder_id], "primary_id": folder_id,
        })
        assert response.json()["ok"] is True
        assert session["primary_path"] == str(mount_path.resolve())
        assert graph_builds[-1] == (relations, enabled, session["graph"])
        # Simulate the cached MCP registry revision changing since graph creation.
        session["session_mcp_revision"] = "previous"
        turn._maybe_refresh_session_graph(session)
        assert graph_builds[-1] == (turn, enabled, session["graph"])
        assert session["code_mode_enabled"] is enabled


def test_local_forks_and_children_inherit_parent_preference(client, graph_builds):
    off = _create(client)
    assert _patch(client, True, 0).json() == _state(True, 1)
    on = _create(client)
    child_off = _create(client, parent_session_id=off)
    fork_off = client.post(f"/api/sessions/{off}/fork").json()
    assert fork_off["ok"] is True
    assert _patch(client, False, 1).json() == _state(False, 2)
    child_on = _create(client, parent_session_id=on)
    fork_on = client.post(f"/api/sessions/{on}/fork").json()
    assert fork_on["ok"] is True
    for sid, enabled in ((child_off, False), (fork_off["new_id"], False),
                         (child_on, True), (fork_on["new_id"], True)):
        assert _find_meta(sid)[0]["code_mode_enabled"] is enabled
        assert server_shared._SESSIONS[sid]["code_mode_enabled"] is enabled
    assert [(module, enabled) for module, enabled, _ in graph_builds] == [
        (crud, False), (crud, True), (crud, False), (crud, False), (crud, True), (crud, True),
    ]


def test_scheduled_fork_inherits_source_preference(client, graph_builds):
    assert _patch(client, True, 0).json() == _state(True, 1)
    source = _create(client, type="scheduled")
    assert _patch(client, False, 1).json() == _state(False, 2)
    run_id = schedule_store.new_run_id()
    schedule_store.record_run({
        "run_id": run_id, "task_name": "Test", "status": "ok", "session_id": source,
    })
    result = client.post(f"/api/schedule/runs/{run_id}/fork").json()
    assert result["ok"] is True
    assert _find_meta(result["session_id"])[0]["code_mode_enabled"] is True
    assert [enabled for _, enabled, _ in graph_builds] == [True, True]


def test_fork_copies_receipt_without_source_authorization_or_details(client, graph_builds):
    assert _patch(client, True, 0).json() == _state(True, 1)
    source = _create(client)
    source_graph = server_shared._SESSIONS[source]["graph"]
    source_config = {"configurable": {"thread_id": source, "project_slug": "default"}}
    header = {"runId": "source-run", "revision": 4, "innerCount": 2, "detailAvailable": True}
    messages = [
        HumanMessage(content="Compute", id="user"),
        AIMessage(content="", id="assistant", tool_calls=[{
            "id": "repl-1", "name": "repl", "args": {"code": "1"},
        }], additional_kwargs={"ginno_code_mode": {"version": 1, "callIds": ["repl-1"]}}),
        ToolMessage(content="Execution failed", id="result", tool_call_id="repl-1", name="repl",
                    status="error", additional_kwargs={"ginno_code_mode": header}),
    ]
    asyncio.run(source_graph.aupdate_state(source_config, {"messages": messages}, as_node="agent"))
    response = client.post(f"/api/sessions/{source}/fork").json()
    assert response["ok"] is True
    child = response["new_id"]
    child_graph = server_shared._SESSIONS[child]["graph"]
    sibling = asyncio.run(child_graph.aget_state({
        "configurable": {"thread_id": child, "project_slug": "default"},
    }))
    copied = sibling.values["messages"][1:]
    assert len(copied) == len(messages)
    assert all(clone.id != original.id for clone, original in zip(copied, messages, strict=True))
    assert "ginno_code_mode" not in copied[1].additional_kwargs
    assert copied[2].tool_call_id == "repl-1"
    assert copied[2].status == "error"
    fork_header = {**header, "detailAvailable": False}
    assert copied[2].additional_kwargs["ginno_code_mode"] == fork_header
    history = client.get(f"/api/sessions/{child}/history").json()
    parent_blocks = [
        block for row in history["messages"] for block in row["blocks"]
        if block.get("executionMode") == "code_mode"
    ]
    assert len(parent_blocks) == 1
    assert parent_blocks[0]["codeMode"] == fork_header
    assert parent_blocks[0]["failed"] is True


def test_external_sessions_use_the_execution_surfaces_own_capability(client, graph_builds):
    assert _patch(client, True, 0).json() == _state(True, 1)
    remote = _create(client, remote_peer="remote")
    channel = _create(client, type="channel", channel="dingtalk")
    for sid in (remote, channel):
        assert _find_meta(sid)[0]["code_mode_enabled"] is False
    assert [enabled for _, enabled, _ in graph_builds] == [False, False]


def test_fork_and_child_inherit_committed_mode_instead_of_creation_seed(client, graph_builds):
    source = _create(client)
    original = server_shared._SESSIONS[source]["graph"]
    asyncio.run(original.aupdate_state(
        {"configurable": {"thread_id": source}}, {CODE_MODE_TURN_KEY: True}, as_node="agent",
    ))
    child = _create(client, parent_session_id=source)
    fork = client.post(f"/api/sessions/{source}/fork").json()
    assert fork["ok"] is True
    for sid in (child, fork["new_id"]):
        assert _find_meta(sid)[0]["code_mode_enabled"] is True
        assert "code_mode_wait" in server_shared._SESSIONS[sid]["graph"].nodes
    assert client.get(f"/api/sessions/{source}").json()["code_mode_enabled"] is False
