import pytest

from ginno_runtime import cli, paths, server_shared
from ginno_runtime.api.sessions._base import _ensure_session
from ginno_runtime.api.stream.turn import _maybe_refresh_session_graph
from ginno_runtime.memory import hindsight
from ginno_runtime.session_meta import _find_meta
from ginno_runtime.testing.fake_model import script
from ginno_runtime.tools.memory_tools import build_memory_tools
from ginno_runtime.world_state import MemorySection, SessionCtx

pytestmark = pytest.mark.unit


def test_toggle_is_scoped_and_survives_reload(client, create_session, monkeypatch):
    sid = create_session([script(text="ok")])
    other = create_session([script(text="other")])
    url = f"/api/sessions/{sid}"
    ctx = SessionCtx(sid, "default")
    paths.memory_index_path().write_text("- native canary")
    assert client.get(url).json()["memory_mode"] == "native"
    assert "native canary" in MemorySection().snapshot(ctx)["global"]
    assert client.patch(url, json={"memory_mode": "typo"}).status_code == 422
    monkeypatch.setitem(server_shared._RUNNING_TURNS, sid, "turn1")
    assert client.patch(url, json={"memory_mode": "off"}).status_code == 409
    server_shared._RUNNING_TURNS.pop(sid)
    for mode, want in [("hindsight", {"memory_recall", "hindsight_retain"}), ("off", set()),
                       ("native", {"memory_recall", "memory_save", "memory_forget", "memory_summarize"})]:
        response = client.patch(url, json={"memory_mode": mode})
        assert response.json()["session"]["memory_mode"] == mode
        assert _find_meta(sid)[0]["memory_mode"] == mode
        entry = server_shared._SESSIONS[sid]
        _maybe_refresh_session_graph(entry)
        assert {n for n in entry["all_tool_names"] if n.startswith(("memory_", "hindsight_"))} == want
        assert bool(MemorySection().snapshot(ctx)) == (mode == "native")
        assert hindsight.session_mode(other) == "native"
        server_shared._SESSIONS.pop(sid)
        restored = _ensure_session(sid)
        assert restored["memory_mode"] == mode
        assert {n for n in restored["all_tool_names"] if n.startswith(("memory_", "hindsight_"))} == want


@pytest.mark.asyncio
async def test_hindsight_calls_only_requested_tools(monkeypatch):
    calls = []

    async def fake(url, bank, name, args):
        assert url == "http://127.0.0.1:8889"
        calls.append((bank, name, args))
        if name == "sync_retain":
            return {"status": "completed"}
        return {"results": [{"text": "first"}, {"text": "second"}]}

    monkeypatch.setattr(hindsight, "call", fake)
    from ginno_runtime.agents import registry as agents_reg
    from ginno_runtime.server_shared import _SESSIONS

    agents_reg.ensure_seeded()
    _SESSIONS["s"] = {"agent_id": "dev", "type": "main"}  # 身份须可核验才暴露 retain
    tools = {t.name: t for t in build_memory_tools("s", "hindsight", "project A")}
    monkeypatch.setenv("GINNO_HINDSIGHT_URL", "http://127.0.0.1:8889")
    assert not calls
    assert await tools["hindsight_retain"].ainvoke({"content": "hello"}) == {"ok": True}
    reply = await tools["memory_recall"].ainvoke({"query": "topic", "limit": 1})
    assert reply["hits"] == [{"text": "first", "scope": "hindsight"}]
    bank = hindsight.bank_for("project A")
    assert bank != hindsight.bank_for("project B")
    assert calls == [(bank, "sync_retain", {"content": "hello"}),
                     (bank, "recall", {"query": "topic", "max_tokens": 1024})]

    async def offline(*args):
        raise ConnectionError("private failure detail")

    monkeypatch.setattr(hindsight, "call", offline)
    failure = await tools["memory_recall"].ainvoke({"query": "topic"})
    assert failure["endpoint"] == "127.0.0.1:8889"
    assert failure["ok"] is False and "hits" not in failure and "private" not in str(failure)


@pytest.mark.parametrize("attach", [True, False])
@pytest.mark.parametrize("mode", ["native", "hindsight", "off"])
def test_exec_passes_mode(monkeypatch, tmp_path, mode, attach):
    received = []

    async def capture(*args, **kwargs):
        received.append(kwargs["memory_mode"])
        return 0

    monkeypatch.setenv("GINNO_FAKE_LLM", "1")
    monkeypatch.setenv("GINNO_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("GINNO_EXEC_NO_ATTACH", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_probe_sidecar", lambda port: attach)
    monkeypatch.setattr(cli, "_run_remote" if attach else "_run", capture)
    with pytest.raises(SystemExit) as result:
        cli.main(["exec", "--cwd", str(tmp_path), "--memory-mode", mode, "--", "hello"])
    assert result.value.code == 0 and received == [mode]


@pytest.mark.asyncio
async def test_attached_old_runtime_does_not_run_wrong_arm(tmp_path, monkeypatch):
    requests = []

    def old_runtime(port, method, path, body):
        requests.append((path, body["memory_mode"]))
        return {"id": "legacy"}

    monkeypatch.setattr(cli, "_rest_json", old_runtime)
    assert await cli._run_remote("hello", cwd=str(tmp_path), port=1234, settle_timeout_s=1, memory_mode="off") == 1
    assert requests == [("/api/sessions", "off")]


def test_hindsight_location(isolated_home, monkeypatch):
    monkeypatch.delenv("GINNO_HINDSIGHT_URL", raising=False)
    default = hindsight.bank_for("default")
    other = hindsight.bank_for("other")
    assert hindsight.target("default") == ("http://127.0.0.1:8888", default)
    monkeypatch.setenv("GINNO_HINDSIGHT_URL", "http://localhost:9000/")
    assert hindsight.target("default") == ("http://localhost:9000", default)
    cfg = paths.home() / "hindsight.json"
    cfg.write_text('{"url":"http://127.0.0.1:8889/","banks":{"default":"ginno-main"}}')
    assert hindsight.target("default") == ("http://127.0.0.1:8889", "ginno-main")
    assert hindsight.target("other") == ("http://127.0.0.1:8889", other)
    cfg.write_text('{"url":"  "}')
    assert hindsight.target("default") == ("http://localhost:9000", default)
    monkeypatch.setenv("GINNO_HINDSIGHT_URL", " ")
    assert hindsight.target("default") == ("http://127.0.0.1:8888", default)


def test_desktop_hindsight_location(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GINNO_HOME", raising=False)
    cfg = tmp_path / ".config/ginno/hindsight.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"url":"http://[::1]:8889","banks":{"default":"ginno-main"}}')
    assert hindsight.target("default") == ("http://[::1]:8889", "ginno-main")
    monkeypatch.setenv("GINNO_HOME", str(tmp_path / "headless"))
    assert hindsight.target("default")[1] != "ginno-main"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "{", "[]", '{"url":42}', '{"url":"http://127.0.0.1:90000"}',
    '{"url":"https://example.org"}', '{"url":"http://127.0.0.1:9@evil.test"}',
    '{"url":"http://localhost:8889/mcp/foo"}', '{"banks":{"default":"../other"}}',
])
async def test_invalid_location_does_not_fall_back_or_send(raw, isolated_home, monkeypatch):
    async def unexpected(*args):
        pytest.fail("invalid target must not reach MCP")

    monkeypatch.setattr(hindsight, "call", unexpected)
    (paths.home() / "hindsight.json").write_text(raw)
    recall, retain = hindsight.build_hindsight_tools("default")
    for tool, args in [(recall, {"query": "topic"}), (retain, {"content": "fact"})]:
        assert await tool.ainvoke(args) == {"ok": False, "error": "invalid_hindsight_config"}



@pytest.mark.asyncio
async def test_hindsight_mcp_url_tracks_config_changes(isolated_home, monkeypatch):
    from contextlib import asynccontextmanager

    import mcp.client.streamable_http as transport

    urls = []

    @asynccontextmanager
    async def capture(url, *, http_client):
        urls.append(url)
        assert not http_client.follow_redirects
        raise ConnectionError("fixture")
        yield

    monkeypatch.setattr(transport, "streamable_http_client", capture)
    monkeypatch.delenv("GINNO_HINDSIGHT_URL", raising=False)
    recall, retain = hindsight.build_hindsight_tools("default")
    first = await recall.ainvoke({"query": "topic"})
    assert first["endpoint"] == "127.0.0.1:8888"
    (paths.home() / "hindsight.json").write_text(
        '{"url":"http://127.0.0.1:8889/","banks":{"default":"ginno-main"}}'
    )
    second = await retain.ainvoke({"content": "fixture"})
    assert second["endpoint"] == "127.0.0.1:8889"
    assert urls == [
        f"http://127.0.0.1:8888/mcp/{hindsight.bank_for('default')}/",
        "http://127.0.0.1:8889/mcp/ginno-main/",
    ]
