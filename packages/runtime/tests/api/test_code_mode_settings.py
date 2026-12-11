"""Native Code Mode defaults at the session API and graph rebuild boundary."""

from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import context_folders, schedule_store, server_shared, settings_store
from ginno_runtime.api.sessions import _base, crud, relations
from ginno_runtime.api.stream import turn
from ginno_runtime.session_meta import _find_meta, _session_meta_upsert
from ginno_runtime.testing.fake_model import ScriptedChatModel, script

pytestmark = pytest.mark.api

_URL = "/api/settings/experiments/code-mode"


def test_the_experimental_preference_endpoint_is_retired(client):
    assert client.get(_URL).status_code == 404
    assert client.patch(_URL, json={"enabled": False, "ifRevision": 0}).status_code == 405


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


def test_code_mode_is_default_on_create_restore_and_rebuild(client, graph_builds, tmp_path):
    # Old settings may still be present on disk after an upgrade.
    settings_store.update(lambda s: {**s, "code_mode": {"enabled": False, "revision": 4}})
    local = _create(client)
    assert _find_meta(local)[0]["code_mode_enabled"] is True
    assert graph_builds[-1][:2] == (crud, True)

    server_shared._SESSIONS.pop(local)
    session = _base._ensure_session(local)
    assert graph_builds[-1] == (_base, True, session["graph"])
    mount_path = tmp_path / "mount"
    mount_path.mkdir()
    folder_id = context_folders.add_folder(str(mount_path))["id"]
    response = client.put(f"/api/sessions/{local}/context", json={
        "folder_ids": [folder_id], "primary_id": folder_id,
    })
    assert response.json()["ok"] is True
    assert session["primary_path"] == str(mount_path.resolve())
    assert graph_builds[-1] == (relations, True, session["graph"])
    session["session_mcp_revision"] = "previous"
    turn._maybe_refresh_session_graph(session)
    assert graph_builds[-1] == (turn, True, session["graph"])


def test_fresh_children_and_forks_use_code_mode_with_legacy_source(client, graph_builds):
    source = _create(client)
    meta, slug = _find_meta(source)
    meta["code_mode_enabled"] = False
    _session_meta_upsert(slug, meta)
    server_shared._SESSIONS.pop(source)
    child = _create(client, parent_session_id=source, type="subagent")
    fork = client.post(f"/api/sessions/{source}/fork").json()
    assert fork["ok"] is True
    for sid in (child, fork["new_id"]):
        assert _find_meta(sid)[0]["code_mode_enabled"] is True
        assert "code_mode_wait" in server_shared._SESSIONS[sid]["graph"].nodes


def test_scheduled_session_and_local_fork_use_code_mode(client, graph_builds):
    source = _create(client, type="scheduled")
    run_id = schedule_store.new_run_id()
    schedule_store.record_run({
        "run_id": run_id, "task_name": "Test", "status": "ok", "session_id": source,
    })
    result = client.post(f"/api/schedule/runs/{run_id}/fork").json()
    assert result["ok"] is True
    assert _find_meta(result["session_id"])[0]["code_mode_enabled"] is True
    assert [enabled for _, enabled, _ in graph_builds] == [True, True]


def test_fork_copies_receipt_without_source_authorization_or_details(client, graph_builds):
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
    remote = _create(client, remote_peer="remote")
    channel = _create(client, type="channel", channel="dingtalk")
    legacy_channel = _create(client, channel="wecom")
    delegation = _create(client, type="delegation")
    a2a = _create(client, type="a2a")
    for sid in (remote, channel, legacy_channel, delegation, a2a):
        assert _find_meta(sid)[0]["code_mode_enabled"] is False
    assert [enabled for _, enabled, _ in graph_builds] == [False] * 5
