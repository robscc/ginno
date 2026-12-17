"""Product boundary tests. No desktop, persistent grants, providers or real user state."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ginno_runtime import cua_native as native, desktop_cua as desk, server
from ginno_runtime.api.sessions.cua import DesktopCommand
from ginno_runtime.hooks import prepare
from ginno_runtime.tools.external_agents import dsh_cua as dsh

pytestmark = pytest.mark.unit


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setattr(desk, "_sessions", {})
    monkeypatch.setattr(desk.server_shared, "_SESSIONS", {"a": {}})
    monkeypatch.setattr(desk.server_shared, "_hooks", None)
    monkeypatch.setattr(desk.cua_access, "ui_attached", lambda sid: True)
    monkeypatch.setattr(desk.cua_access, "root_session", lambda sid: sid)
    monkeypatch.setattr("ginno_runtime.api.sessions.cua.root_session", lambda sid: sid)
    monkeypatch.setattr("ginno_runtime.api.sessions.cua.ui_attached", lambda sid: True)
    monkeypatch.setattr(desk, "sys", SimpleNamespace(platform="darwin"))
    return desk.server_shared._SESSIONS


async def command(command, backend="dsh", generation="", **kwargs):
    return await desk.control(
        "a", DesktopCommand(command=command, backend=backend, generation=generation, **kwargs)
    )


@pytest.fixture
def service(host, monkeypatch):
    calls = []

    async def call(name, args):
        assert name == "cua_run_code" and set(args) == {"description", "code", "timeoutMs"}
        program = args["code"]
        assert program.startswith("await (async()=>{")
        calls.append(program)
        if "getApp(" in program:
            return 'WINDOWS=[["77",0,0,800,600],["92",10,12,640,480]]'
        return "UNCHANGED" if "win.scroll(" in program else "OBSERVED"

    monkeypatch.setattr(dsh, "_grant", lambda home, app: 12)

    @asynccontextmanager
    async def connection(home):
        assert home == desk.paths.home() / "cua-dsh-textedit"
        try:
            yield dsh.Desktop(home, 12, call)
        finally:
            calls.append("closed")

    monkeypatch.setattr(dsh, "desktop", connection)
    return calls


async def granted(operation="scroll_down"):
    assert desk.tools("a") == []
    data = await command("enable")
    gen = data["generation"]
    rows = await command("select", generation=gen, allow_launch=True)
    assert rows["windows"][1] == {"window": "92", "bounds": [10, 12, 640, 480]}
    assert not desk.tools("a")
    data = await command("authorize", generation=gen, window="92", operation=operation)
    assert data["stage"] == "granted"
    return gen


@pytest.mark.asyncio
async def test_dsh_once(service):
    gen = await granted()
    (t,) = desk.tools("a")
    assert (
        t.name == "dsh_computer_use"
        and "scroll_down" in t.description
        and set(t.args) == {"operation"}
    )
    assert desk.tools("other") == []
    with prepare.bind("a", None, expected=gen):
        result = await t.ainvoke(
            {"type": "tool_call", "id": "c", "name": t.name, "args": {"operation": "scroll_down"}}
        )
    assert result.content == "DISPATCHED_READBACK_UNCHANGED"
    assert result.artifact.dispatched and result.artifact.verified is None
    assert len(service) == 3 and service[-1] == "closed"
    code = service[1]
    assert 'const id="92";' in code and code.count("win.scroll(") == 1
    assert "getApp(" not in code and "deltaLinesY:-1" in code and "useSystemInput" not in code
    assert (
        code.index("before=await read") < code.index("win.scroll(") < code.index("after=await read")
    )
    assert "getWindow(id)" in service[0] and "current.length!==1" in service[0]
    assert not desk.tools("a") and (await command("execute", generation=gen))["code"] == "STALE"
    assert len(service) == 3


@pytest.mark.asyncio
async def test_dsh_observe_only(service):
    gen = await granted("observe")
    assert (await command("execute", generation=gen))["result"] == "OBSERVED"
    assert "scroll(" not in service[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["revoked", "owner", "detached", "prepare", "stale", "takeover", "stop", "revoke"]
)
async def test_denials(service, host, monkeypatch, reason):
    gen = await granted()
    if reason == "revoked":
        monkeypatch.setattr(dsh, "_grant", lambda *a: 13)
    if reason == "owner":
        host["a"] = {}
    if reason == "detached":
        monkeypatch.setattr(desk.cua_access, "ui_attached", lambda sid: False)
    if reason == "prepare":
        monkeypatch.setattr(prepare, "run", AsyncMock(side_effect=prepare.Veto("PREPARE_DENIED")))
    if reason in ("takeover", "stop", "revoke"):
        await command(reason)
    with prepare.bind("a", None, expected="expired" if reason == "stale" else gen):
        _, evidence = await desk.execute(desk._sessions.get("a"), gen)
    assert evidence.dispatched is not True and len(service) == 2 and service[-1] == "closed"
    assert not desk.tools("a")


@pytest.mark.asyncio
async def test_cancel_inflight(service):
    gen = await granted()
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    desk._sessions["a"].client._call = blocked
    task = asyncio.create_task(command("execute", generation=gen))
    await asyncio.wait_for(started.wait(), 2)
    assert (await command("takeover"))["outcome"] == "unknown"
    assert await task == dict(stage="off", outcome="unknown", evidence=desk.UNKNOWN.public())
    assert service[-1] == "closed" and not desk.tools("a")


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
async def test_cancel_during_selection(service, external):
    data = await command("enable")
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Future()

    desk._sessions["a"].client.select = blocked
    task = asyncio.create_task(command("select", generation=data["generation"], allow_launch=True))
    await asyncio.wait_for(started.wait(), 2)
    if external:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        # select can already have launched the approved target via DSH.
        assert (await command("stop"))["outcome"] == "unknown"
        assert (await task)["evidence"] == desk.UNKNOWN.public()
    assert service == ["closed"] and "a" not in desk._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        'WINDOWS=[["1",1,2,3,4],["1",5,6,7,8]]',
        'WINDOWS=[["1;evil",1,2,3,4]]',
        'WINDOWS=[["0",1,2,3,4]]',
        "unexpected secret",
    ],
)
async def test_bad_window(service, raw):
    data = await command("enable")
    desk._sessions["a"].client._call = AsyncMock(return_value=raw)
    error = await command("select", generation=data["generation"], allow_launch=True)
    assert error["code"] == "protocol" and "secret" not in str(error)


def test_api(host, monkeypatch):
    base = "http://127.0.0.1:8787"
    url = "/api/sessions/a/computer-use"
    h = {"Origin": base, "X-CUA-Session": "a"}
    client = TestClient(server.app, base_url=base, client=("127.0.0.1", 1312))
    assert client.post(url, json={"command": "status"}).status_code == 403
    assert client.post(url, json={"command": "status"}, headers=h).json() == {"stage": "off"}
    for extra in ({"code": "anything"}, {"text": "secret"}, {"operation": "fill"}, {"args": []}):
        assert (
            client.post(
                url, json={"command": "enable", "backend": "native", **extra}, headers=h
            ).status_code
            == 422
        )
    monkeypatch.setattr(desk.sys, "platform", "linux")
    for backend in ("native", "dsh"):
        result = client.post(url, json={"command": "enable", "backend": backend}, headers=h).json()
        assert result["code"] == "UNSUPPORTED"
    monkeypatch.setattr("ginno_runtime.api.sessions.cua.family_running", lambda sid: True)
    assert (
        client.post(url, json={"command": "enable", "backend": "native"}, headers=h).status_code
        == 409
    )
    assert client.post(url, json={"command": "takeover"}, headers=h).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["UNTRUSTED_PATH", "NOT_INSTALLED", "SIGNATURE_UNSUPPORTED", "INVALID_SIGNATURE", "AX_DENIED"],
)
async def test_native_diagnostics(host, case, tmp_path, monkeypatch):
    root = tmp_path.resolve() / (
        "swap" if case == "UNTRUSTED_PATH" else "Ginno.app/Contents/Resources/resources/runtime"
    )
    root.mkdir(parents=True)
    exe = root / "ginno-runtime"
    exe.touch()
    if case != "NOT_INSTALLED":
        binary = root / "GinnoAX.app/Contents/MacOS/GinnoAX"
        binary.parent.mkdir(parents=True)
        binary.touch()
    monkeypatch.setattr(native, "sys", SimpleNamespace(frozen=True, platform="darwin"))
    monkeypatch.setattr(native.platform, "mac_ver", lambda: ("15.1",))
    monkeypatch.setattr(native, "_process_path", lambda pid: exe)
    monkeypatch.setattr(
        native,
        "_verify",
        AsyncMock(side_effect=native.Denied(case) if case == "INVALID_SIGNATURE" else None),
    )
    monkeypatch.setattr(native, "_leaf", AsyncMock(side_effect=[b"a", b"b"]))
    if case == "AX_DENIED":
        monkeypatch.setattr(native.NativeClient, "preflight", AsyncMock(return_value={"ax": False}))
    result = await command("enable", "native")
    assert result["code"] == case and not desk.tools("a") and not desk._sessions


@pytest.mark.asyncio
async def test_native_scroll(host, monkeypatch):
    w = native.Window("window", "com.apple.TextEdit", "sig", "hash", "42", "born", (1, 2, 300, 400))
    cls = native.NativeClient
    monkeypatch.setattr(cls, "preflight", AsyncMock(return_value={"ax": True, "screen": False}))
    monkeypatch.setattr(cls, "select", AsyncMock(return_value=(w,)))
    monkeypatch.setattr(cls, "authorize", AsyncMock())
    observations = AsyncMock(
        side_effect=[
            {"nodes": [dict(role="AXScrollArea", position=v, ref="fresh", sameArea=True)]}
            for v in (0.1, 0.4)
        ]
    )
    monkeypatch.setattr(cls, "observe", observations)

    async def action(self, op, ref, *, prepare):
        assert (op, ref) == ("down", "fresh") and await prepare(None)
        return native.Receipt("t", "dispatched")

    monkeypatch.setattr(cls, "act", action)
    gen = (await command("enable", "native"))["generation"]
    await command("select", "native", gen, pid=42)
    await command("authorize", "native", gen, operation="scroll_down", window="window")
    assert desk.tools("a")[0].name == "ginno_computer_use"
    result = await command("execute", "native", gen)
    assert (
        result["evidence"]["verified"]
        and observations.await_count == 2
        and "fresh" not in str(result)
    )


@pytest.mark.asyncio
async def test_graph_refresh_on_grant_and_revoke(service, host, monkeypatch):
    from ginno_runtime.api.stream import turn

    builds = []

    def build(**kwargs):
        builds.append(kwargs["all_tools"])
        return object()

    monkeypatch.setattr(turn, "build_graph", build)
    monkeypatch.setattr(desk.server_shared, "_mcp", None)
    session = host["a"]
    session.update(session_id="a", model=object(), workspace="", project_slug="default")
    await granted()
    turn._maybe_refresh_session_graph(session)
    assert (
        "dsh_computer_use" in session["all_tool_names"]
        and "ginno_computer_use" not in session["all_tool_names"]
    )
    turn._maybe_refresh_session_graph(session)
    assert len(builds) == 1
    await command("revoke")
    turn._maybe_refresh_session_graph(session)
    assert len(builds) == 2 and "dsh_computer_use" not in session["all_tool_names"]


@pytest.mark.asyncio
async def test_no_extra_model_arguments_or_rebinding(service):
    from pydantic import ValidationError

    await granted()
    (old,) = desk.tools("a")
    with pytest.raises(ValidationError):
        await old.ainvoke({"operation": "scroll_down", "code": "not allowed"})
    with pytest.raises(ValidationError):
        await old.ainvoke({"operation": "observe"})
    await command("stop")
    await granted()
    with prepare.bind("a", None):
        assert await old.ainvoke({"operation": "scroll_down"}) == "STALE"
    assert len(service) == 3
    await command("stop")


@pytest.mark.asyncio
async def test_timeout_consumes_authority(service):
    gen = await granted()
    desk._sessions["a"].expires = 0
    result = await command("execute", generation=gen)
    assert result["evidence"]["dispatched"] is False and service[-1] == "closed"


@pytest.mark.asyncio
async def test_dsh_no_launch_consent(service):
    data = await command("enable")
    result = await command("select", generation=data["generation"])
    assert result["stage"] == "closed" and service == ["closed"]


@pytest.mark.asyncio
async def test_fixed_programs_against_synthetic_window_changes(service, tmp_path):
    """Run the actual JS with a closed fake provider, never the installed DSH."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("requires Node for offline TypeScript subset")
    gen = await granted()
    await command("execute", generation=gen)
    setup, action, _ = service
    script = (
        """
for(const mode of ['ok','swapped','moved','secure','locked','permission','duplicate','after']){
 let dispatched=0, reads=0, calls=0;
 const selected={windowId:'92',isOnScreen:true,bounds:{x:1,y:2,width:400,height:300},title:'private'};
 const other={...selected,windowId:'77'};
 const output=[];
 const inspect=x=>output.push(x);
 const cua={
 getCapabilities:async()=>({platform:'macos',methods:['listWindows','getState','scroll'],
 sessionLocked:mode==='locked'&&calls>0,permissions:{accessibility:mode!=='permission'||!calls,screenRecording:true}}),
 getApp:async path=>{
  if(path!=='/System/Applications/TextEdit.app')throw Error('path');
  return {getWindows:async()=>{
    if(!calls++)return [other,selected];
    if(mode==='swapped'||(mode==='after'&&dispatched))return [other];
    if(mode==='duplicate')return [selected,selected];
    if(mode==='moved')return [{...selected,bounds:{...selected.bounds,x:50}}];
    return [selected,other];
  },getWindow:async windowId=>({windowId,getAccessibilityTree:async()=>{reads++;return mode==='secure'?'AXSecureTextField':'private';},
  scroll:async p=>{if(windowId!=='92'||p.deltaLinesY!==-1||p.relative!==true)throw Error('scope');dispatched++;return {dispatched:true};}})};
 }};
 try {\n"""
        + setup
        + "\n"
        + action
        + """\n} catch {output.push('blocked');}
 console.log(JSON.stringify([mode,dispatched,reads,output]));
}
"""
    )
    result = subprocess.run(
        [node, "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
        cwd=tmp_path.resolve(),
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path.resolve()),
            "GINNO_HOME": str(tmp_path.resolve() / "ginno"),
            "DSH_HOME": str(tmp_path.resolve() / "dsh"),
            "CHROME_USER_DATA_DIR": str(tmp_path.resolve() / "chrome"),
        },
    )
    assert "private" not in result.stdout
    rows = [json.loads(row) for row in result.stdout.splitlines()]
    assert len(rows) == 8
    for mode, dispatched, reads, output in rows:
        assert dispatched == int(mode in ("ok", "after"))
        if mode == "ok":
            assert reads == 2 and output[-1] == "UNCHANGED"
        else:
            assert output[-1] in ("blocked", "LOCKED", "TCC")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["one", "missing", "multiple", "mixed", "changed"])
async def test_explicit_window_discovery_never_grants(host, monkeypatch, case):
    from dataclasses import replace

    w = native.Window("window", "com.apple.TextEdit", "sig", "hash", "42", "born", (1, 2, 300, 400))
    cls = native.NativeClient
    monkeypatch.setattr(cls, "preflight", AsyncMock(return_value={"ax": True}))
    find = AsyncMock(return_value=(w,))
    if case == "mixed":
        find.return_value = (w, replace(w, generation="other", pid="43", bounds=(5, 6, 301, 402)))
    elif case in ("missing", "multiple"):
        find.side_effect = native.Denied("NO_APP" if case == "missing" else "MULTIPLE_APPS")
    monkeypatch.setattr(cls, "select", find)
    grant = AsyncMock(side_effect=native.Denied("STALE_APP"))
    monkeypatch.setattr(cls, "authorize", grant)
    observe, act = AsyncMock(), AsyncMock()
    monkeypatch.setattr(cls, "observe", observe)
    monkeypatch.setattr(cls, "act", act)
    gen = (await command("enable", "native"))["generation"]
    find.assert_not_awaited()
    result = await command("select", "native", gen)
    find.assert_awaited_once_with(None)
    grant.assert_not_awaited()
    assert not desk.tools("a")
    if case in ("one", "changed"):
        assert result["stage"] == "authorize" and not result["window"]
        assert result["windows"] == [{"window": "window", "bounds": w.bounds}]
        if case == "changed":
            denied = await command("authorize", "native", gen, window="window", operation="observe")
            assert denied["code"] == "STALE_APP" and not desk.tools("a")
        else:
            await command("revoke", "native", gen)
    else:
        assert result["code"] == {"missing": "NO_APP", "multiple": "MULTIPLE_APPS", "mixed": "STALE"}[case]
    observe.assert_not_awaited()
    act.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("AX_READ", "AX_READ"),
        ("TREE_LIMIT", "TREE_LIMIT"),
        ("NO_GRANT", "NO_GRANT"),
        ("NATIVE_ERROR", "NATIVE_ERROR"),
        ("AX_READ private-window-title", "FAILED"),
        (None, "IPC_FAILED"),
    ],
)
async def test_native_observe_denial_is_specific_and_redacted(host, monkeypatch, caplog, failure, expected):
    """Exercise the full private protocol without launching GinnoAX or reading a window."""
    window = dict(
        generation="private-window", bounds=[0, 0, 80, 60],
        app=dict(bundle="com.apple.TextEdit", signer="leaf", cdhash="hash", pid="42", birth="10"),
    )
    calls = []

    async def exchange(frame):
        request = json.loads(frame)
        method = request["method"]
        calls.append(method)
        reply = dict(id=request["id"], pid=43)
        if method == "observe":
            if failure is None:
                raise BrokenPipeError("private-window-title")
            reply["error"] = failure
        else:
            reply["result"] = {
                "preflight": {"ax": True}, "select": {"windows": [window]}, "authorize": window,
            }[method]
        return json.dumps(reply).encode() + b"\n"

    pipe = SimpleNamespace(pid=43, exchange=exchange, close=AsyncMock())
    monkeypatch.setattr(native._Pipe, "launch", AsyncMock(return_value=pipe))
    gen = (await command("enable", "native"))["generation"]
    await command("select", "native", gen)
    granted = await command("authorize", "native", gen, window=window["generation"], operation="observe")
    assert granted["stage"] == "granted"
    result = await command("execute", "native", gen)
    assert result["result"].split()[0] == expected, result
    assert result["stage"] == "closed" and result["evidence"]["code"] == "REJECTED"
    assert result["evidence"]["dispatched"] is False and result["evidence"]["verified"] is None
    assert "private-window" not in str(result) + caplog.text and gen not in caplog.text
    assert f"stage=executing operation=observe code={expected} possible=False" in caplog.text
    assert not desk.tools("a") and not desk._sessions
    assert (await command("execute", "native", gen))["code"] == "STALE"
    assert calls == ["preflight", "select", "authorize", "observe"]
    pipe.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_native_readback_failure_never_reports_not_sent(host, monkeypatch, caplog):
    window = native.Window("w", "com.apple.TextEdit", "sig", "hash", "42", "born", (1, 2, 300, 400))
    cls = native.NativeClient
    monkeypatch.setattr(cls, "preflight", AsyncMock(return_value={"ax": True}))
    monkeypatch.setattr(cls, "select", AsyncMock(return_value=(window,)))
    monkeypatch.setattr(cls, "authorize", AsyncMock())
    observe = AsyncMock(side_effect=[
        {"nodes": [dict(role="AXScrollArea", position=0.1, ref="area")]}, native.Denied("AX_READ"),
    ])
    monkeypatch.setattr(cls, "observe", observe)
    dispatched = []

    async def action(self, op, ref, *, prepare):
        assert await prepare(None)
        dispatched.append((op, ref))
        return native.Receipt("t", "dispatched")

    monkeypatch.setattr(cls, "act", action)
    gen = (await command("enable", "native"))["generation"]
    await command("select", "native", gen)
    await command("authorize", "native", gen, operation="scroll_down", window="w")
    result = await command("execute", "native", gen)
    assert result["result"].split()[0] == "AX_READ"
    assert result["evidence"] == desk.UNKNOWN.public()
    assert "stage=executing operation=scroll_down code=AX_READ possible=True" in caplog.text
    assert dispatched == [("down", "area")] and observe.await_count == 2
    assert not desk.tools("a") and not desk._sessions
