"""Real pipes and process group, no DSH, credentials, helper or desktop."""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from ginno_runtime.tools.external_agents import dsh_cua as cua

APP = Path("/System/Applications/Calculator.app")
KEY = "a" * 64

_FAKE = r"""
import sys,os,json,time
from pathlib import Path
home = Path(os.environ['DSH_HOME'])
mode = (home/'mode').read_text()
assert sys.argv[1:] == ['--profile','cua-mcp']
assert os.environ['DSH_CUA_CONSENT']=='elicit'
assert os.environ['DSH_PERMISSION_MODE']=='read-only'
assert 'DEEPSEEK_API_KEY' not in os.environ
assert Path.cwd() == Path(os.environ['HOME']) == Path(os.environ['DSH_CUA_WORKSPACE'])
print('sensitive',file=sys.stderr)
for raw in sys.stdin:
    req=json.loads(raw)
    with (home/'requests').open('a') as log: log.write(raw)
    if mode=='stall':
        (home/'pid').write_text(str(os.getpid()))
        time.sleep(60)
    method=req['method']
    if method=='initialize':
        assert req['params']['capabilities']=={}
        result={'protocolVersion':'2025-11-25','serverInfo':{'name':'dsh_cua','version':'0.3.0-rc.2'}}
    elif method=='notifications/initialized': continue
    elif method=='tools/list':
        schema={'type':'object','required':['description','code'],'properties':{k:{'type':'string'} for k in ('code','description')}}
        result={'tools':[{'name':'cua_get_api_reference'},{'name':'cua_reset'}]}
        if mode!='missing': result['tools'].append({'name':'cua_run_code','inputSchema':schema})
    elif req['params']['name']=='cua_get_api_reference':
        result={'content':[{'type':'text','text':'cua.getApp getWindows getCapabilities sensitive'}]}
        if mode=='revoke':
            path=next((home/'storages').glob('*.json'))
            data=json.loads(path.read_text())
            next(iter(data['global']['applications'].values()))['revoked']+=1
            path.write_text(json.dumps(data))
    else:
        result={'content':[{'type':'text','text':'GINNO_WINDOWS=3' if mode!='bad' else 'sensitive'}], 'isError':mode=='error'}
    reply={'jsonrpc':'2.0','id':req['id'],'result':result}
    if mode=='ask': reply={'jsonrpc':'2.0','id':1,'method':'elicitation/create','params':{'message':'sensitive'}}
    print(json.dumps(reply),flush=True)
sys.exit(9 if mode=='exit' else 0)
"""


@pytest.fixture
def private(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    cli = home / "fake"
    cli.write_text(f"#!{sys.executable}\n" + _FAKE)
    cli.chmod(0o700)
    (home / "mode").write_text("success")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sensitive")
    monkeypatch.setenv("DSH_CUA_CONSENT", "allow")
    monkeypatch.setattr(cua, "_CLI", cli)
    monkeypatch.setattr(cua, "_supported", lambda: True)
    monkeypatch.setattr(cua, "_profile", lambda h: h / "profiles/cua-mcp")
    monkeypatch.setattr(cua, "_identity", lambda app: KEY)
    return home


def grant(home, **row):
    name = "cua_permissions_" + hashlib.sha256(os.fsencode(home / "profiles/cua-mcp")).hexdigest()
    (home / "storages").mkdir()
    data = {
        "unit": {"name": name, "version": 1},
        "global": {"migrated": True, "applications": {KEY: {"revoked": 0, "sessions": {}, **row}}},
    }
    (home / "storages" / f"{name}.json").write_text(json.dumps(data))


def run(home, mode="success", timeout=6):
    (home / "mode").write_text(mode)
    return asyncio.run(cua.delegate_window_count(home=home, app=APP, timeout=timeout))


def requests(home):
    return [json.loads(line) for line in (home / "requests").read_text().splitlines()]


@pytest.mark.parametrize(
    "row",
    [
        {},
        {"sessions": {"old": {"decision": "allow"}}},
        {"always": {"id": "wrong"}},
        {
            "always": {"id": KEY, "name": "Calculator"},
            "alwaysDeny": {"id": KEY, "name": "Calculator"},
        },
    ],
)
def test_no_authority_no_spawn(private, row):
    grant(private, **row)
    state = cua.detect(home=private, app=APP)
    assert state.cli_available and state.profile_supported and state.cua_loaded is None
    assert state.target_authorized is False
    assert run(private).meta["code"] == "grant"
    assert not (private / "requests").exists()


def test_explicit_count(private):
    grant(private, always={"id": KEY, "name": "Calculator"})
    assert cua.detect(home=private, app=APP).code == "unprobed"
    result = run(private)
    assert result.stop_reason == "success" and result.meta["window_count"] == 3
    assert all(
        result.meta[k] is True
        for k in ("dispatched", "verified", "cua_loaded", "target_authorized")
    )
    assert not result.transcript and "sensitive" not in repr(result)
    calls = [r["params"] for r in requests(private) if r["method"] == "tools/call"]
    assert [c["name"] for c in calls] == ["cua_get_api_reference", "cua_run_code"]
    args = calls[1]["arguments"]
    assert set(args) == {"description", "code"}
    assert args["code"].count("cua.getApp(") == 1 and json.dumps(str(APP)) in args["code"]
    assert args["code"].count(".getWindows()") == 1


@pytest.mark.parametrize(
    ("mode", "code", "sent"),
    [
        ("missing", "protocol", False),
        ("ask", "protocol", False),
        ("revoke", "grant", False),
        ("error", "operation", True),
        ("bad", "operation", True),
        ("exit", "exit", True),
    ],
)
def test_fails_closed(private, mode, code, sent):
    grant(private, always={"id": KEY, "name": "Calculator"})
    result = run(private, mode)
    assert result.stop_reason == "error" and result.meta["code"] == code
    assert result.meta["dispatched"] is sent and not result.meta["verified"]
    assert "sensitive" not in repr(result) and "window_count" not in result.meta
    assert sum(r.get("params", {}).get("name") == "cua_run_code" for r in requests(private)) == int(
        sent
    )


def test_timeout(private):
    grant(private, always={"id": KEY, "name": "Calculator"})
    assert run(private, "stall", 1).stop_reason == "timeout"
    with pytest.raises(ProcessLookupError):
        os.kill(int((private / "pid").read_text()), 0)


def test_cancel(private):
    grant(private, always={"id": KEY, "name": "Calculator"})
    (private / "mode").write_text("stall")

    async def cancel():
        task = asyncio.create_task(cua.delegate_window_count(home=private, app=APP))
        async with asyncio.timeout(5):
            while not (private / "pid").exists():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    with pytest.raises(ProcessLookupError):
        os.kill(int((private / "pid").read_text()), 0)


def test_reject_untrusted_paths(tmp_path):
    with pytest.raises(ValueError):
        cua._identity(tmp_path / "Test.app")
    profile = tmp_path / "profiles/cua-mcp"
    profile.mkdir(parents=True)
    (profile / "cordis.patch.yml").write_text("!!js injected")
    with pytest.raises(ValueError):
        cua._profile(tmp_path)


def test_multiple_persistent_targets_refused(private):
    grant(private, always={"id": KEY, "name": "Calculator"})
    path = next((private / "storages").glob("*.json"))
    data = json.loads(path.read_bytes())
    data["global"]["applications"]["b" * 64] = {"always": {"id": "b" * 64, "name": "Other"}}
    path.write_text(json.dumps(data))
    assert run(private).meta["code"] == "grant"
    assert not (private / "requests").exists()


def test_probe_uses_fixed_help_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_CUA_CONSENT", "allow")
    argv = cua._Help().build_argv("--approval-policy never", "edit", str(tmp_path), None, "evil")
    assert argv[:2] == ["/usr/bin/env", "-i"]
    assert argv[-4:] == [str(cua._CLI), "--profile", "cua-mcp", "--help"]
    assert "DSH_CUA_CONSENT=elicit" in argv and "DSH_PERMISSION_MODE=read-only" in argv
    assert "evil" not in argv and "--approval-policy never" not in argv


def test_unsupported_install_no_fallback(private, monkeypatch):
    monkeypatch.setattr(cua, "_supported", lambda: False)
    result = run(private)
    assert result.meta["cli_available"] and not result.meta["profile_supported"]
    assert result.meta["code"] == "unsupported" and result.meta["target_authorized"] is None
    assert not (private / "requests").exists()
