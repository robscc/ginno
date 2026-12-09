import asyncio
import json
import shutil
import subprocess

import httpx
import pytest

from ginno_runtime import server
from ginno_runtime.delegated_chat import connector_git, connectors, runtime
from ginno_runtime.delegated_chat.shim import ShimError

pytestmark = pytest.mark.api
BASE = "/api/delegated-chat/plugins"
URL = "https://git.example.org/team/fixture.git"
SECRET = "fixture-secret-9b92"
MANIFEST = {
    "manifest_version": 1, "protocol_version": 1, "id": "fixture", "name": "Fixture",
    "entry": "src/shim.py", "auto_reply": True,
    "fields": [{"id": "peer", "label": "Peer"}, {"id": "token", "label": "Token", "secret": True}],
}


@pytest.fixture
def repository(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    trace = tmp_path / "trace"
    source = f"TRACE = {str(trace)!r}\n" + '''
import json
import os
import sys
from pathlib import Path

operation = sys.argv[1]
if operation == "--ginno-run" and Path(TRACE + ".bad-run").exists() and DISCOVERY:
    sys.exit(1)
assert os.environ.get("GINNO_HOST_TEST_SECRET") is None
assert os.environ.get("GINNO_HOME") is None
home = Path(os.environ["HOME"])
assert home == Path.cwd()
peer = None
mode = None
selected = []
if operation != "--ginno-probe":
    _, _, config_arg, config_file, secret_arg, secret_file, data_arg, workdir = sys.argv
    assert (config_arg, secret_arg, data_arg) == ("--config", "--secrets", "--data-dir")
    assert Path(workdir) == home
    config = json.loads(Path(config_file).read_text())
    assert Path(secret_file).stat().st_mode & 0o777 == 0o600
    assert json.loads(Path(secret_file).read_text())["token"].startswith("fixture-secret-")
    assert "token" not in config["values"]
    mode, peer = config["mode"], config["values"].get("peer")
    (home / "ledger").write_text(operation)
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    with open(TRACE, "a") as log:
        log.write(json.dumps([operation, method, peer]) + "\\n")
    response = {"type": "response", "id": request["id"], "ok": True}
    if method == "hello":
        response["result"] = {"version": 1, "capabilities": {"requires_confirmation": True,
            "auto_reply_cursor": SUPPORTS_AUTO and (operation == "--ginno-probe" or mode == "auto"),
            "contact_discovery": DISCOVERY}}
    elif method == "bindings.list" and Path(TRACE + ".revoked").exists():
        response.update(ok=False, error={"code": "REFUSED", "message": "fixture token revoked"})
    elif method == "bindings.list":
        peers = ([peer] if peer else []) + selected
        response["result"] = {"bindings": [{"binding_ref": "fixture:" + name,
            "account_label": "Account", "peer_label": name} for name in peers]}
    elif DISCOVERY and method == "contacts.list":
        response["result"] = {"contacts": [{"contact_ref": name, "account_label": "Account", "peer_label": name}
                                           for name in ("second", "third")]}
    elif DISCOVERY and operation == "--ginno-run" and method == "contacts.bind":
        name = request["params"]["contact_ref"]
        if name not in selected:
            selected.append(name)
        response["result"] = {"binding": {"binding_ref": "fixture:" + name,
            "account_label": "Account", "peer_label": name}}
    elif method == "sync.head" and peer != "unreadable":
        assert request["params"] == {"binding_ref": "fixture:" + peer}
        response["result"] = {"cursor": 1}
    else:
        response.update(ok=False, error={"code": "REFUSED", "message": "fixture failure"})
    print(json.dumps(response), flush=True)
'''
    git = shutil.which("git")
    assert git

    def commit(manifest=MANIFEST, entry=source, *, symlink=False):
        (repo / "ginno-connector.json").write_text(json.dumps(manifest))
        script = repo / "src" / "shim.py"
        script.parent.mkdir(exist_ok=True)
        script.unlink(missing_ok=True)
        if symlink:
            script.symlink_to("/outside.py")
        else:
            script.write_text(f"DISCOVERY = {manifest.get('contact_discovery', False)!r}\n"
                              f"SUPPORTS_AUTO = {manifest.get('auto_reply', False)!r}\n" + entry)
        subprocess.run([git, "-C", str(repo), "add", "--", "ginno-connector.json", "src/shim.py"], check=True)
        subprocess.run([git, "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture"], check=True)
        return subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run([git, "init", "-q", str(repo)], check=True)
    head = commit()
    control = {"calls": [], "fail": False, "clone_gate": None}
    git_command = connector_git._git

    async def git_fixture(cwd, *args, **kwargs):
        if args[0] != "clone":
            return await git_command(cwd, *args, **kwargs)
        assert args[1:7] == ("--bare", "--depth=1", "--no-tags", "--single-branch", "--template=", "--")
        assert args[-2].startswith("https://git.example.org/")
        control["calls"].append(args[-2])
        if gate := control["clone_gate"]:
            await gate.wait()
        if control["fail"]:
            raise connector_git.ConnectorError("GIT_COMMAND_FAILED")
        # Substitute a local transport at the clone boundary. Inspect actual commit objects thereafter.
        proc = await asyncio.create_subprocess_exec(git, "clone", "--bare", "--no-local", "--quiet", "--",
                                                     str(repo), str(cwd / "repository.git"))
        assert await proc.wait() == 0
        return b""

    monkeypatch.setenv("GINNO_HOST_TEST_SECRET", "private-host-env")
    monkeypatch.setattr(connector_git, "_git", git_fixture)
    return control, trace, head, commit


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost")


async def poll_job(http, job_id):
    async with asyncio.timeout(10):
        while True:
            response = await http.get(f"{BASE}/installations/{job_id}")
            assert response.status_code == 200
            body = response.json()
            if body["state"] != "running":
                return body
            await asyncio.sleep(0.005)


async def start_install(http, url=URL):
    response = await http.post(f"{BASE}/installations", json={"url": url})
    assert response.status_code == 202, response.text
    return response.json()


def calls_for(trace, mode):
    return [row[1] for line in trace.read_text().splitlines() if (row := json.loads(line))[0] == mode]


@pytest.mark.asyncio
async def test_install_single_flight_stages_retry_and_concurrent_id_collision(isolated_home, repository, monkeypatch):
    ctl, trace, head, _ = repository
    probe_entered, release_probe = asyncio.Event(), asyncio.Event()
    probe = connectors._protocol_probe

    async def gated_probe(*args):
        probe_entered.set()
        await release_probe.wait()
        await probe(*args)

    monkeypatch.setattr(connectors, "_protocol_probe", gated_probe)
    async with server.app.router.lifespan_context(server.app), client() as http:
        ctl.update(fail=True, clone_gate=asyncio.Event())
        job = await start_install(http)
        duplicate = await start_install(http, "https://GIT.example.org:443/team/fixture.git")
        assert duplicate["id"] == job["id"]
        progress = (await http.get(f"{BASE}/installations/{job['id']}")).json()
        assert progress["stages"] == {"clone": "running", "manifest": "waiting", "protocol": "waiting"}
        ctl["clone_gate"].set()
        failure = await poll_job(http, job["id"])
        assert failure["stages"]["clone"] == "failed"
        assert failure["error"] == "GIT_COMMAND_FAILED"
        assert ctl["calls"] == [URL]
        assert (await http.get(BASE)).json() == {"plugins": []}
        assert not trace.exists()
        assert not list((isolated_home / "delegated-connectors").glob(".install-*"))

        ctl["fail"] = False
        retry = await start_install(http)
        assert retry["id"] != job["id"]
        async with asyncio.timeout(10):
            await probe_entered.wait()
        sibling = await start_install(http, "https://git.example.org/team/sibling.git")
        progress = (await http.get(f"{BASE}/installations/{retry['id']}")).json()
        assert progress["stages"] == {"clone": "passed", "manifest": "passed", "protocol": "running"}
        assert (await http.get(BASE)).json() == {"plugins": []}
        release_probe.set()
        success, conflict = await asyncio.gather(poll_job(http, retry["id"]), poll_job(http, sibling["id"]))
        assert list(success["stages"].values()) == ["passed", "passed", "passed"]
        assert success["state"] == "succeeded"
        assert conflict["state"] == "failed" and conflict["error"] == "PLUGIN_ID_CONFLICT"
        assert calls_for(trace, "--ginno-probe") == ["hello"]
        listing = (await http.get(BASE)).json()["plugins"]
        assert [(p["manifest"]["id"], p["status"], p["commit"]) for p in listing] == [("fixture", "unconfigured", head)]
        assert runtime.service() is None
        assert (await http.post(f"{BASE}/installations", json={"url": URL})).status_code == 409


@pytest.mark.asyncio
async def test_managed_configuration_is_read_only_private_and_active_after_restart(
    isolated_home, repository,
):
    _, trace, head, commit = repository
    config = {"revision": 0, "mode": "review", "values": {"peer": "original"}, "secrets": {"token": SECRET}}
    path = f"{BASE}/fixture"
    async with server.app.router.lifespan_context(server.app), client() as http:
        job = await start_install(http)
        assert (await poll_job(http, job["id"]))["state"] == "succeeded"
        # Changing the upstream HEAD cannot change the installed commit or the running entry.
        commit(entry="raise AssertionError('must never run')")
        invalid = await http.put(f"{path}/config", json=config | {"secrets": {"token": {"raw": SECRET}}})
        assert invalid.status_code == 422 and SECRET not in invalid.text
        check = await http.post(f"{path}/test", json=config)
        assert check.status_code == 200 and check.json() == {
            "ok": True, "stages": {"account_binding": "passed", "history_read": "passed"}, "error": None,
        }
        assert calls_for(trace, "--ginno-check") == ["hello", "bindings.list", "sync.head"]
        assert runtime.service() is None
        assert (await http.get(BASE)).json()["plugins"][0]["revision"] == 0
        saved = await http.put(f"{path}/config", json=config)
        assert saved.status_code == 200 and SECRET not in saved.text
        first = saved.json()
        assert first["status"] == "online" and first["commit"] == head
        assert first["secret_fields_set"] == ["token"] and first["revision"] == 1
        bindings = (await http.get("/api/delegated-chat/bindings")).json()["bindings"]
        assert [(b["binding_ref"], b["instance_id"]) for b in bindings] == [("fixture:original", first["instance_id"])]
        assert bindings[0]["capabilities"]["requires_confirmation"] is True
        assert "auto_reply_cursor" not in bindings[0]["capabilities"]
        pool = runtime.service().shim
        with pytest.raises(ShimError, match="UNKNOWN_BINDING"):
            await pool.request(first["instance_id"], "sync.head", {"binding_ref": "fixture:other"})
        with pytest.raises(ShimError, match="UNSUPPORTED"):
            await pool.request(first["instance_id"], "send.submit", {"binding_ref": "fixture:original", "auto_reply_cursor": 1})

        revoked = trace.with_suffix(".revoked")
        revoked.touch()
        assert (await http.get(BASE)).json()["plugins"] == [first | {"status": "offline"}]
        assert (await http.get("/api/delegated-chat/bindings")).json()["bindings"] == []
        revoked.unlink()
        assert (await http.get(BASE)).json()["plugins"] == [first]

        unreadable = {"revision": 1, "mode": "auto", "values": {"peer": "unreadable"}}
        result = (await http.post(f"{path}/test", json=unreadable)).json()
        assert result == {"ok": False, "stages": {"account_binding": "passed", "history_read": "failed"},
                          "error": "HISTORY_UNREADABLE"}
        assert (await http.put(f"{path}/config", json=unreadable)).status_code == 422
        assert (await http.get(BASE)).json()["plugins"] == [first]

        same = await http.put(f"{path}/config", json=config | {"revision": 1})
        assert same.json() == first
        update = {"revision": 1, "mode": "auto", "values": {"peer": "new"}}
        changed = await asyncio.gather(*(http.put(f"{path}/config", json=update) for _ in range(2)))
        assert sorted(r.status_code for r in changed) == [200, 409]
        second = next(r.json() for r in changed if r.status_code == 200)
        assert second["revision"] == 2 and second["instance_id"] != first["instance_id"]
        with pytest.raises(ShimError, match="NOT_READY"):
            await pool.request(first["instance_id"], "sync.head", {"binding_ref": "fixture:original"})
        state = isolated_home / "delegated-connectors"
        assert len(list(state.glob("fixture/*/secrets.json"))) == 1
        assert not list(state.glob(".check-*"))
        assert all("send." not in row and "sync.ack" not in row and "sync.open" not in row
                   for row in calls_for(trace, "--ginno-check"))
        assert calls_for(trace, "--ginno-run").count("hello") == 2

    async with server.app.router.lifespan_context(server.app), client() as http:
        assert (await http.get(BASE)).json()["plugins"] == [second]
        [binding] = (await http.get("/api/delegated-chat/bindings")).json()["bindings"]
        assert binding["binding_ref"] == "fixture:new" and binding["instance_id"] == second["instance_id"]
        assert binding["capabilities"]["auto_reply_cursor"] and not binding["capabilities"]["requires_confirmation"]
        assert SECRET not in (await http.get(BASE)).text

        before = calls_for(trace, "--ginno-check")
        downgrade = await http.put(f"{path}/config", json={"revision": 2, "mode": "review", "values": {"peer": "new"}})
        assert downgrade.status_code == 200 and calls_for(trace, "--ginno-check") == before
        [binding] = (await http.get("/api/delegated-chat/bindings")).json()["bindings"]
        assert binding["capabilities"]["requires_confirmation"] and "auto_reply_cursor" not in binding["capabilities"]

    # Tampering with the cached entry never turns into execution after restart.
    entry = isolated_home / "delegated-connectors" / "fixture" / "entry.py"
    entry.chmod(0o600)
    entry.write_text(entry.read_text() + "\n# changed after installation\n")
    before = calls_for(trace, "--ginno-run")
    async with server.app.router.lifespan_context(server.app), client() as http:
        [plugin] = (await http.get(BASE)).json()["plugins"]
        assert plugin["status"] == "offline" and plugin["commit"] == head
        assert (await http.get("/api/delegated-chat/bindings")).json()["bindings"] == []
        assert calls_for(trace, "--ginno-run") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["traversal", "symlink", "invalid_version", "boolean_version", "float_version", "bad_hello"])
async def test_invalid_repository_leaves_no_installed_code(isolated_home, repository, fault):
    _, trace, _, commit = repository
    if fault == "traversal":
        commit(MANIFEST | {"entry": "../shim.py"}, entry="print('must not run')")
    elif fault == "symlink":
        commit(symlink=True)
    elif fault == "invalid_version":
        commit(MANIFEST | {"protocol_version": 2}, entry="print('must not run')")
    elif fault == "boolean_version":
        commit(MANIFEST | {"manifest_version": True}, entry="print('must not run')")
    elif fault == "float_version":
        commit(MANIFEST | {"protocol_version": 1.0}, entry="print('must not run')")
    else:
        commit(entry="print('invalid protocol frame', flush=True)")
    async with server.app.router.lifespan_context(server.app), client() as http:
        job = await start_install(http)
        failure = await poll_job(http, job["id"])
        assert failure["state"] == "failed"
        assert failure["stages"]["protocol" if fault == "bad_hello" else "manifest"] == "failed"
        assert (await http.get(BASE)).json()["plugins"] == []
        assert not (isolated_home / "delegated-connectors" / "fixture").exists()
        assert not trace.exists()


@pytest.mark.asyncio
async def test_install_rejects_untrusted_origin_protocol_and_embedded_secrets(isolated_home, repository):
    control, _, _, _ = repository
    async with server.app.router.lifespan_context(server.app), client() as http:
        forbidden = await http.post(f"{BASE}/installations", json={"url": URL}, headers={"origin": "https://foreign.test"})
        assert forbidden.status_code == 403
        for url in ("file:///tmp/fixture", "ext::sh -c echo", "ssh://git.example.org/team/fixture",
                    "https://git.example.org/../fixture", "https://git.example.org:444/team/fixture",
                    f"https://user:{SECRET}@git.example.org/team/fixture", f"{URL}?token={SECRET}"):
            invalid = await http.post(f"{BASE}/installations", json={"url": url})
            assert invalid.status_code == 422 and invalid.json() == {"code": "INVALID_GIT_URL"}
            assert SECRET not in invalid.text
        assert control["calls"] == []
        assert not (isolated_home / "delegated-connectors").exists()


@pytest.mark.asyncio
async def test_git_subprocess_enforces_transport_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    # Use an existing Git repository so a transport-policy regression could actually clone it.
    repo = tmp_path / "git-source"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    with pytest.raises(connector_git.ConnectorError, match="GIT_COMMAND_FAILED"):
        await connector_git._git(tmp_path, "clone", "--bare", "--", repo.as_uri(), "blocked.git")
    assert not (tmp_path / "blocked.git").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_update_to_discovery_preserves_pinned_identity_and_config(isolated_home, repository, configured):
    _, trace, base, commit = repository
    target = f"{BASE}/fixture"
    directory = isolated_home / "delegated-connectors" / "fixture"
    async with server.app.router.lifespan_context(server.app), client() as http:
        job = await start_install(http)
        assert (await poll_job(http, job["id"]))["state"] == "succeeded"
        [old] = (await http.get(BASE)).json()["plugins"]
        if configured:
            config = {"revision": 0, "values": {"peer": "original"}, "secrets": {"token": SECRET}}
            old = (await http.put(f"{target}/config", json=config)).json()
            generation = old["instance_id"].rsplit(":", 1)[1]
            data = directory / generation / "data" / "previous-ledger"
            data.write_bytes(b"preserve this ledger")
        assert old["commit"] == base
        request = {"revision": old["revision"]}
        assert (await http.post(f"{target}/updates", json={"revision": request["revision"] + 1})).status_code == 409

        commit(MANIFEST | {"id": "changed"})
        wrong = await http.post(f"{target}/updates", json=request)
        assert wrong.status_code == 202
        assert (await poll_job(http, wrong.json()["id"]))["error"] == "PLUGIN_ID_CHANGED"
        assert (await http.get(BASE)).json()["plugins"] == [old]

        discovery = MANIFEST | {"contact_discovery": True, "auto_reply": False, "fields": MANIFEST["fields"][1:]}
        commit(discovery, entry="print('invalid protocol frame', flush=True)")
        broken = await http.post(f"{target}/updates", json=request)
        assert (await poll_job(http, broken.json()["id"]))["stages"]["protocol"] == "failed"
        assert (await http.get(BASE)).json()["plugins"] == [old]

        updated_commit = commit(discovery)
        if configured:
            bad_run = trace.with_suffix(".bad-run")
            bad_run.touch()
            attempt = await http.post(f"{target}/updates", json=request)
            assert (await poll_job(http, attempt.json()["id"]))["error"] == "UPDATE_START_FAILED"
            assert (await http.get(BASE)).json()["plugins"] == [old]
            assert data.read_bytes() == b"preserve this ledger"
            bad_run.unlink()
        result = await http.post(f"{target}/updates", json=request)
        assert result.status_code == 202
        assert (await poll_job(http, result.json()["id"]))["state"] == "succeeded"
        [plugin] = (await http.get(BASE)).json()["plugins"]
        assert plugin["commit"] == updated_commit and plugin["manifest"]["contact_discovery"]
        assert plugin["revision"] == old["revision"] + 1 and plugin["instance_id"] == old["instance_id"]
        assert plugin["values"] == {} and plugin["secret_fields_set"] == old["secret_fields_set"]
        if configured:
            assert plugin["status"] == "online"
            assert data.read_bytes() == b"preserve this ledger"
            same = await http.put(f"{target}/config", json={"revision": plugin["revision"], "values": {}})
            assert same.json() == plugin
        else:
            assert plugin["status"] == "unconfigured"
            account = {"revision": plugin["revision"], "values": {}, "secrets": {"token": SECRET}}
            tested = await http.post(f"{target}/test", json=account)
            assert tested.json()["stages"] == {"account_binding": "passed", "history_read": "passed"}
            saved = await http.put(f"{target}/config", json=account)
            assert saved.status_code == 200 and saved.json()["status"] == "online"
            plugin = saved.json()
        instance_id = plugin["instance_id"]
        pool = runtime.service().shim
        assert pool.contact_sources() == [instance_id]
        found = await pool.discover_contacts("")
        for row in found:
            bound = await pool.bind_contact(instance_id, row["contact_ref"])
            assert bound["instance_id"] == instance_id and bound["capabilities"]["requires_confirmation"]
        rows = (await http.get("/api/delegated-chat/bindings")).json()
        assert rows["contact_discovery"] is True
        assert {row["binding_ref"] for row in rows["bindings"]} == (
            {"fixture:second", "fixture:third", "fixture:original"} if configured else {"fixture:second", "fixture:third"}
        )
        assert all(row["instance_id"] == instance_id for row in rows["bindings"])
        with pytest.raises(ShimError, match="INVALID_ARGUMENT"):
            await pool.request(instance_id, "send.submit", {"binding_ref": "fixture:second", "text": "draft"})
        same_tip = await http.post(f"{target}/updates", json={"revision": plugin["revision"]})
        assert (await poll_job(http, same_tip.json()["id"]))["state"] == "succeeded"
        assert (await http.get(BASE)).json()["plugins"] == [plugin]

    async with server.app.router.lifespan_context(server.app), client() as http:
        [restored] = (await http.get(BASE)).json()["plugins"]
        assert restored == plugin
        assert (await http.get("/api/delegated-chat/bindings")).json()["contact_discovery"]
