from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from ginno_runtime import paths, settings_store, subagent_scheduler

pytestmark = pytest.mark.api

_URL = "/api/settings"


def test_subagent_cap_round_trips_and_applies_immediately(client, monkeypatch):
    monkeypatch.delenv("GINNO_SUBAGENT_MAX", raising=False)
    for cap in (1, 16, 17, 128):
        response = client.patch(_URL, json={"subagent_max_concurrent": cap})
        assert response.status_code == 200, response.text
        assert client.get(_URL).json()["subagent"]["max_concurrent"] == cap
        assert subagent_scheduler.max_concurrent() == cap


def test_background_limit_is_immediate_and_independent(client):
    from ginno_runtime.tasks import store

    settings_store.update(lambda _: {
        "background_tasks": {"default_timeout_s": 450, "shell_handoff_commands": {"demo": ["build"]}},
        "subagent": {"max_concurrent": 9},
    })
    assert store.config()["max_concurrent"] == 5
    for cap in (128, 1, 35):
        assert client.patch(_URL, json={"background_tasks_max_concurrent": cap}).status_code == 200
        assert store.config()["max_concurrent"] == cap
        saved = client.get(_URL).json()
        assert saved["subagent"]["max_concurrent"] == 9
        assert saved["background_tasks"] == {
            "max_concurrent": cap, "default_timeout_s": 450, "shell_handoff_commands": {"demo": ["build"]},
        }


def test_concurrent_patches_keep_other_fields_and_nested_siblings(client):
    settings_store.update(lambda _: {
        "context": {"log_retention_days": 7, "memory_max_chars": 1234},
        "subagent": {"max_concurrent": 5, "custom_option": "retain"},
        "devswap": {"lastwords": {"mode": "notify", "another_option": True}},
        "env": {"USER_ENTRY": "preserve"},
        "code_mode": {"enabled": True, "revision": 3},
    })
    ready = Barrier(2, timeout=10)

    def submit(data):
        ready.wait()
        return client.patch(_URL, json=data)

    with ThreadPoolExecutor(max_workers=2) as workers:
        log_change = workers.submit(submit, {"log_retention_days": 14, "language": "zh-CN"})
        agent_change = workers.submit(submit, {"subagent_max_concurrent": 8, "restart_recovery": "auto"})
        for change in (log_change, agent_change):
            response = change.result(timeout=10)
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}

    saved = settings_store.load_doc().data
    assert saved["context"] == {"log_retention_days": 14, "memory_max_chars": 1234}
    assert saved["subagent"] == {"max_concurrent": 8, "custom_option": "retain"}
    assert saved["devswap"] == {"lastwords": {"mode": "auto", "another_option": True}}
    assert saved["language"] == "zh-CN"
    assert saved["env"] == {"USER_ENTRY": "preserve"}
    assert saved["code_mode"] == {"enabled": True, "revision": 3}


def test_explicit_zero_disables_log_cleanup_and_duplicate_patch_does_not_write(client, monkeypatch):
    response = client.patch(_URL, json={"log_retention_days": 0})
    assert response.status_code == 200, response.text
    assert settings_store.load_doc().data["context"]["log_retention_days"] == 0

    def unexpected_write(_):
        pytest.fail("unchanged preferences must not trigger an atomic write")

    monkeypatch.setattr(settings_store, "_atomic_write_locked", unexpected_write)
    assert client.patch(_URL, json={"log_retention_days": 0}).json() == {"ok": True}
    assert client.patch(_URL, json={}).json() == {"ok": True}


@pytest.mark.parametrize("invalid", [
    {"log_retention_days": ""},
    {"log_retention_days": None},
    {"log_retention_days": False},
    {"log_retention_days": 91},
    {"background_tasks_max_concurrent": 0},
    {"background_tasks_max_concurrent": 129},
    {"background_tasks_max_concurrent": True},
    {"background_tasks_max_concurrent": 1.5},
    {"background_tasks_max_concurrent": "128"},
    {"background_tasks_max_concurrent": None},
    {"subagent_max_concurrent": 0},
    {"subagent_max_concurrent": 129},
    {"subagent_max_concurrent": True},
    {"subagent_max_concurrent": 17.5},
    {"subagent_max_concurrent": "128"},
    {"bypass_permissions": "false"},
    {"restart_recovery": "incorrect"},
    {"tool_output_offload": "yes"},
    {"tool_output_offload": True},
    {"code_mode": {"enabled": True}},
    {"env": {"KEY": "value"}},
])
def test_patch_rejects_invalid_or_unowned_fields_without_writing(client, invalid):
    settings_store.update(lambda _: {"context": {"log_retention_days": 7}})
    path = paths.settings_path()
    before = path.read_bytes()
    assert client.patch(_URL, json=invalid).status_code == 422
    assert path.read_bytes() == before


def test_patch_preserves_corrupt_settings_and_returns_recovery(client):
    path = paths.settings_path()
    raw = b'{"context":'
    path.write_bytes(raw)
    response = client.patch(_URL, json={"log_retention_days": 7})
    assert response.status_code == 409
    assert response.json()["error"] == "settings_corrupt"
    assert path.read_bytes() == raw


def test_tool_label_catalog_tracks_registered_names(client, monkeypatch):
    from langchain_core.tools import tool

    from ginno_runtime import graph, server_shared
    from ginno_runtime.mcp.registry import MCPRegistry
    from ginno_runtime.tools import browser_tools, mod_tools

    @tool
    def future_tool() -> str:
        """Fixture for a tool added to the shared graph registration."""
        pytest.fail("listing names must never execute tools")

    def unexpected_browser(*args, **kwargs):
        pytest.fail("listing names must not bind browser upload paths")

    monkeypatch.setattr(graph, "ALL_DOCUMENT_TOOLS", [*graph.ALL_DOCUMENT_TOOLS, future_tool])
    monkeypatch.setattr(browser_tools, "build_browser_tools", unexpected_browser)
    monkeypatch.setattr(mod_tools, "_REGISTRY", {})
    monkeypatch.setitem(server_shared._SESSIONS, "catalog-fixture", {
        "all_tool_names": ["future_session_tool", "session_mcp_private_fixture", "mcp_disconnected_tool"],
    })
    mcp_names = ["mcp_search_fixture_list"]
    registry = MCPRegistry()
    monkeypatch.setattr(registry, "list_wrapped_tools", lambda: mcp_names)
    monkeypatch.setattr(server_shared, "_mcp", registry)
    mod_tools.register_tool("fixture", "future_mod_tool")

    before = paths.settings_path().read_bytes()
    response = client.get(f"{_URL}/tool-labels").raise_for_status().json()
    names = response["names"]
    assert names == sorted(set(names))
    assert {
        "read_file", "browser_navigate", "future_tool", "future_session_tool",
        "mcp_search_fixture_list", "mcp__fixture__future_mod_tool",
    }.issubset(names)
    assert {"session_mcp_private_fixture", "mcp_disconnected_tool"}.isdisjoint(names)
    mcp_names.append("mcp_search_fixture_new_tool")
    assert mcp_names[-1] in client.get(f"{_URL}/tool-labels").raise_for_status().json()["names"]
    assert paths.settings_path().read_bytes() == before


def test_tool_label_changes_keep_other_overrides_and_reset_one_key(client):
    settings_store.update(lambda _: {"tool_labels": {"read_file": "Read it", "bash": "Run it"}})
    ready = Barrier(2, timeout=10)

    def submit(changes):
        ready.wait()
        return client.patch(_URL, json={"tool_label_changes": changes}).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=2) as workers:
        changes = [workers.submit(submit, value) for value in ({"bash": None}, {"future_tool": "My tool"})]
        for future in changes:
            assert future.result(timeout=10) == {"ok": True}
    assert settings_store.load_doc().data["tool_labels"] == {"read_file": "Read it", "future_tool": "My tool"}
    assert client.patch(_URL, json={"tool_label_changes": {"future_tool": 42}}).status_code == 422


def test_tool_output_offload_switch_persists_under_context(client):
    settings_store.update(lambda _: {"context": {"log_retention_days": 7, "tool_output_offload": "off"}})
    assert client.patch(_URL, json={"tool_output_offload": "spill"}).status_code == 200
    saved = settings_store.read_settings()
    assert saved["context"] == {"log_retention_days": 7, "tool_output_offload": "spill"}
    assert client.patch(_URL, json={"tool_output_offload": "off"}).status_code == 200
    assert settings_store.read_settings()["context"]["tool_output_offload"] == "off"


def test_global_recap_model_requires_enabled_chat_and_can_reset(client):
    configs = [
        {"id": "chat", "enabled": True, "models": ["small", "large"]},
        {"id": "off", "enabled": False, "models": ["small"]},
        {"id": "speech", "enabled": True, "kind": "asr", "models": ["small"]},
    ]
    settings_store.update(lambda _: {"model_configs": configs, "language": "en"})
    choice = {"provider": "chat", "model": "small"}
    assert client.patch(_URL, json={"recap_model": choice}).status_code == 200
    for invalid in [{"provider": p, "model": "small"} for p in ("off", "speech", "missing")] + [
        {**choice, "model": "gone"}, {**choice, "other": 1}, {}, "invalid",
    ]:
        assert client.patch(_URL, json={"recap_model": invalid}).status_code == 422
    assert client.get(_URL).json()["recap_model"] == choice
    assert client.patch(_URL, json={"recap_model": None}).status_code == 200
    assert settings_store.load_doc().data == {"model_configs": configs, "language": "en", "recap_model": None}
