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

    async def fake(bank, name, args):
        calls.append((bank, name, args))
        if name == "sync_retain":
            return {"status": "completed"}
        return {"results": [{"text": "first"}, {"text": "second"}]}

    monkeypatch.setattr(hindsight, "call", fake)
    tools = {t.name: t for t in build_memory_tools("s", "hindsight", "project A")}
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
