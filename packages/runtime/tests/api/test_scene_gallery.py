"""API tests for the scene gallery — browse, install, update, uninstall.

The gallery is untrusted input reaching the user's machine through a ``git``
clone. What these tests pin down:

- Installation reads exactly two blobs, writes exactly two files plus one
  record, and never leaves anything else under ``$GINNO_HOME/scenes``.
- Everything that can be refused is refused *before* anything is written:
  bad digests, invalid manifests, incompatible protocols, built-in ids,
  manually installed directories (unless the user takes them over).
- An update keeps the previous scene when the new one fails, and the official
  default source is used when none is given.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ginno_runtime import server
from ginno_runtime.delegated_chat import connector_git
from ginno_runtime.scene_gallery import DEFAULT_SOURCE

pytestmark = pytest.mark.api

BASE = "/api/scenes"
URL = "https://git.example.org/gallery.git"
CODE = "export default function createScene() {\n  return { mount() {}, resize() {}, update() {}, render() {}, destroy() {} }\n}\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def _manifest(scene_id: str, **patch) -> str:
    data = {"apiVersion": 1, "id": scene_id, "name": f"Scene {scene_id}", "version": "1.0.0",
            "renderer": "canvas2d", "entry": "scene.mjs", "maxActors": 18}
    data.update(patch)
    return json.dumps(data, ensure_ascii=False)


def _sha(payload: bytes | str) -> str:
    return hashlib.sha256(payload.encode() if isinstance(payload, str) else payload).hexdigest()


def _row(scene_id: str, **patch) -> dict:
    row = {"id": scene_id, "path": f"plugins/{scene_id}", "name": f"Scene {scene_id}", "version": "1.0.0",
           "renderer": "canvas2d", "maxActors": 18}
    row.update(patch)
    return row


def _index(*rows: dict) -> str:
    return json.dumps({"apiVersion": 1, "plugins": list(rows)}, ensure_ascii=False)


def _install_manual(home: Path, scene_id: str, code: str = CODE, extra: str | None = None) -> Path:
    directory = home / "scenes" / scene_id
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(_manifest(scene_id), encoding="utf-8")
    (directory / "scene.mjs").write_text(code, encoding="utf-8")
    if extra is not None:
        (directory / extra).write_text("keep me", encoding="utf-8")
    return directory


def _entries(home: Path) -> list[str]:
    root = home / "scenes"
    return sorted(path.name for path in root.iterdir()) if root.is_dir() else []


def _visible(home: Path) -> list[str]:
    return [name for name in _entries(home) if not name.startswith(".")]


def _hidden(home: Path) -> list[str]:
    return [name for name in _entries(home) if name.startswith(".")]


def _record(home: Path, scene_id: str) -> dict:
    return json.loads((home / "scenes" / ".installed.json").read_text(encoding="utf-8"))["scenes"][scene_id]


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A local gallery repository, cloned through the real ``git`` plumbing."""
    repo = tmp_path / "source"
    repo.mkdir()
    git = shutil.which("git")
    assert git, "git is required for the gallery tests"

    def write(path: str, data: str | bytes) -> None:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            target.write_text(data, encoding="utf-8")
        else:
            target.write_bytes(data)

    def commit(message: str = "fixture") -> str:
        subprocess.run([git, "-C", str(repo), "add", "-A", "--", "."], check=True)
        subprocess.run([git, "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                        "-c", "core.hooksPath=/dev/null", "commit", "-qm", message], check=True)
        return subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run([git, "-C", str(repo), "-c", "init.defaultBranch=main", "init", "-q"], check=True)
    write("plugins/pulse/manifest.json", _manifest("pulse", name="脉冲"))
    write("plugins/pulse/scene.mjs", CODE)
    write("plugins/pulse/source.ts", "// entry wrapper; the installer must not ship this file\n")
    write("plugins/cycling/manifest.json", _manifest("cycling", renderer="webgl", maxActors=12))
    write("plugins/cycling/scene.mjs", "// cycling bundle\n")
    write("plugins/orbit/manifest.json", _manifest("orbit"))
    write("plugins/orbit/scene.mjs", "// shadows the built-in scene\n")
    write("plugins/broken/manifest.json", json.dumps({"apiVersion": 1, "id": "broken"}))
    write("plugins/broken/scene.mjs", CODE)
    write("docs/pulse.png", PNG)
    write("gallery.json", _index(
        _row("pulse", name="脉冲", description="同心圆环", author="robscc", license="MIT", preview="docs/pulse.png",
             bytes=len(CODE), sha256={"manifest": _sha(_manifest("pulse", name="脉冲")), "code": _sha(CODE)}),
        _row("cycling", renderer="webgl", maxActors=12, sha256={"code": "0" * 64}),
        _row("orbit"),
        _row("nebula", renderer="webgl", minHostApi=2),
    ))
    head = commit()
    control = {"fail": False, "calls": [], "plugin_gate": None, "clone_gate": None}
    git_command = connector_git._git

    async def git_fixture(cwd: Path, *args: str, **kwargs) -> bytes:
        if args[0] != "clone":
            # The gate holds reads of plugin files only; listing the index is never blocked.
            if args[1] == "ls-tree" and args[-1].startswith("plugins/") and control["plugin_gate"] is not None:
                await control["plugin_gate"].wait()
            return await git_command(cwd, *args, **kwargs)
        assert args[1:7] == ("--bare", "--depth=1", "--no-tags", "--single-branch", "--template=", "--")
        assert args[-2].startswith("https://")
        control["calls"].append(args[-2])
        if control["clone_gate"] is not None:
            await control["clone_gate"].wait()
        if control["fail"]:
            raise connector_git.ConnectorError("GIT_COMMAND_FAILED")
        # Substitute a local transport at the clone boundary; objects are read for real afterwards.
        proc = await asyncio.create_subprocess_exec(
            git, "clone", "--bare", "--no-local", "--quiet", "--", str(repo), str(cwd / "repository.git")
        )
        assert await proc.wait() == 0
        return b""

    monkeypatch.setattr(connector_git, "_git", git_fixture)
    return SimpleNamespace(repo=repo, write=write, commit=commit, control=control, head=head)


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost")


async def poll(http: httpx.AsyncClient, job_id: str) -> dict:
    async with asyncio.timeout(15):
        while True:
            response = await http.get(f"{BASE}/installations/{job_id}")
            assert response.status_code == 200, response.text
            body = response.json()
            if body["state"] != "running":
                return body
            await asyncio.sleep(0.01)


async def start(http: httpx.AsyncClient, scene_id: str, **body) -> tuple[int, dict]:
    response = await http.post(f"{BASE}/installations", json={"id": scene_id, "source": URL, **body})
    assert response.status_code in (202, 404, 409, 422, 503), response.text
    return response.status_code, response.json()


async def install_ok(http: httpx.AsyncClient, scene_id: str, **body) -> dict:
    status, job = await start(http, scene_id, **body)
    assert status == 202, job
    return await poll(http, job["id"])


async def gallery_view(http: httpx.AsyncClient, **params) -> dict:
    response = await http.get(f"{BASE}/gallery", params={"source": URL, **params})
    assert response.status_code == 200, response.text
    return response.json()


async def settled_view(http: httpx.AsyncClient, **params) -> dict:
    """Poll until no background clone is running and return the last read."""
    async with asyncio.timeout(15):
        while True:
            body = await gallery_view(http, **params)
            if not body.get("refreshing"):
                return body
            await asyncio.sleep(0.01)


async def fresh_view(http: httpx.AsyncClient, **params) -> dict:
    """Ask for a refresh and wait for the background clone to settle.

    ``refresh=true`` is stale-while-revalidate: with a clone on disk it answers at
    once with ``refreshing: true`` and swaps the new clone in behind the response.
    """
    await gallery_view(http, refresh=True, **params)
    return await settled_view(http, **params)


# ------------------------------------------------------------------ browsing


async def test_gallery_lists_the_index_and_merges_local_state(isolated_home, source):
    _install_manual(isolated_home, "pulse")
    _install_manual(isolated_home, "rain")
    async with server.app.router.lifespan_context(server.app), client() as http:
        body = await gallery_view(http)
        assert (body["source"], body["commit"], body["stale"], body["error"]) == (URL, source.head, False, None)
        rows = {row["id"]: row for row in body["items"]}
        assert set(rows) == {"pulse", "cycling", "orbit", "nebula"}
        pulse = rows["pulse"]
        assert (pulse["name"], pulse["version"], pulse["renderer"], pulse["origin"]) == ("脉冲", "1.0.0", "canvas2d", "index")
        assert (pulse["description"], pulse["author"], pulse["license"], pulse["preview"]) == ("同心圆环", "robscc", "MIT", "docs/pulse.png")
        assert (pulse["installed"], pulse["installedVersion"], pulse["managed"], pulse["state"]) == (True, "1.0.0", "manual", "installed")
        assert (rows["cycling"]["state"], rows["cycling"]["managed"], rows["cycling"]["installed"]) == ("installable", None, False)
        assert (rows["nebula"]["state"], rows["nebula"]["minHostApi"]) == ("incompatible", 2)
        assert rows["orbit"]["state"] == "conflict"
        assert body["skipped"] == []
        # A second look reuses the clone instead of fetching again.
        await gallery_view(http)
        assert source.control["calls"] == [URL]


async def test_gallery_enumerates_plugin_directories_when_the_index_is_missing(isolated_home, source):
    (source.repo / "gallery.json").unlink()
    head = source.commit("drop the index")
    async with server.app.router.lifespan_context(server.app), client() as http:
        body = await gallery_view(http)
        assert body["commit"] == head
        rows = {row["id"]: row for row in body["items"]}
        assert set(rows) == {"pulse", "cycling", "orbit"}
        assert rows["pulse"]["origin"] == "tree"
        assert (rows["pulse"]["state"], rows["pulse"]["description"], rows["pulse"]["preview"]) == ("installable", "", None)
        assert body["skipped"] == [{"id": "broken", "reason": "unsupported renderer or entry"}]


async def test_invalid_index_is_reported_instead_of_falling_back_to_enumeration(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        for bad in ("{not json", _index(_row("pulse", preview="../secret.png")),
                    _index(_row("pulse", preview="docs/pulse.svg")),
                    _index(_row("pulse", path="plugins/other")), _index(_row("pulse"), _row("pulse")),
                    _index(_row("pulse", minHostApi=0)), _index(_row("pulse", sha256={"code": "xyz"}))):
            source.write("gallery.json", bad)
            source.commit("bad index")
            body = await fresh_view(http)
            assert body["items"] == [] and body["error"]["code"] == "INVALID_INDEX", bad
            status, job = await start(http, "pulse")
            assert (status, job["code"]) == (503, "INVALID_INDEX"), bad
        # A valid index again: the same clone directory recovers without a restart.
        source.write("gallery.json", _index(_row("pulse")))
        source.commit("restore the index")
        assert [row["id"] for row in (await fresh_view(http))["items"]] == ["pulse"]


async def test_offline_gallery_serves_the_stale_clone_and_still_installs(isolated_home, source):
    source.control["fail"] = True
    async with server.app.router.lifespan_context(server.app), client() as http:
        offline = await gallery_view(http)
        assert (offline["commit"], offline["items"], offline["stale"]) == (None, [], False)
        assert offline["error"] == {"code": "SOURCE_UNREACHABLE", "message": "GIT_COMMAND_FAILED"}
        status, problem = await start(http, "pulse")
        assert (status, problem["code"]) == (503, "SOURCE_UNREACHABLE")
        source.control["fail"] = False
        assert (await fresh_view(http))["commit"] == source.head
        source.control["fail"] = True
        stale = await fresh_view(http)
        assert (stale["commit"], stale["stale"], stale["error"]["code"]) == (source.head, True, "SOURCE_UNREACHABLE")
        assert [row["id"] for row in stale["items"]] == ["pulse", "cycling", "orbit", "nebula"]
        assert (await install_ok(http, "pulse"))["state"] == "succeeded"


async def test_refresh_answers_from_the_cache_while_the_clone_runs_in_background(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        warm = await gallery_view(http)
        assert (warm["commit"], warm["refreshing"]) == (source.head, False)
        source.write("gallery.json", _index(
            _row("pulse", name="脉冲 v2"), _row("cycling"), _row("orbit"),
            _row("nebula", renderer="webgl", minHostApi=2),
        ))
        released = source.commit("second release")
        gate = asyncio.Event()
        source.control["clone_gate"] = gate
        # refresh=true with a clone on disk must not wait on the network clone.
        async with asyncio.timeout(1):
            pending = await gallery_view(http, refresh=True)
        assert (pending["commit"], pending["refreshing"], pending["stale"]) == (source.head, True, False)
        assert {row["id"]: row for row in pending["items"]}["pulse"]["name"] == "脉冲"
        gate.set()
        source.control["clone_gate"] = None
        settled = await settled_view(http)
        assert (settled["commit"], settled["refreshing"], settled["stale"]) == (released, False, False)
        assert {row["id"]: row for row in settled["items"]}["pulse"]["name"] == "脉冲 v2"
        assert source.control["calls"] == [URL, URL]


async def test_expired_cache_answers_at_once_and_refreshes_in_the_background(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        warm = await gallery_view(http)
        for meta in (isolated_home / "scenes" / ".gallery").glob("*.json"):
            data = json.loads(meta.read_text(encoding="utf-8"))
            data["fetchedAt"] = 0
            meta.write_text(json.dumps(data), encoding="utf-8")
        source.write("gallery.json", _index(
            _row("pulse", name="脉冲 v3"), _row("cycling"), _row("orbit"),
            _row("nebula", renderer="webgl", minHostApi=2),
        ))
        released = source.commit("after the hour")
        gate = asyncio.Event()
        source.control["clone_gate"] = gate
        async with asyncio.timeout(1):
            first = await gallery_view(http)
        assert (first["commit"], first["refreshing"]) == (warm["commit"], True)
        gate.set()
        source.control["clone_gate"] = None
        settled = await settled_view(http)
        assert (settled["commit"], settled["refreshing"]) == (released, False)


async def test_background_refresh_failure_keeps_the_clone_and_reports_stale(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        warm = await gallery_view(http)
        gate = asyncio.Event()
        source.control["clone_gate"] = gate
        async with asyncio.timeout(1):
            pending = await gallery_view(http, refresh=True)
        assert (pending["commit"], pending["refreshing"]) == (warm["commit"], True)
        source.control["fail"] = True
        gate.set()
        source.control["clone_gate"] = None
        settled = await settled_view(http)
        assert (settled["commit"], settled["stale"], settled["refreshing"]) == (warm["commit"], True, False)
        assert settled["error"]["code"] == "SOURCE_UNREACHABLE"
        assert [row["id"] for row in settled["items"]] == ["pulse", "cycling", "orbit", "nebula"]


async def test_source_url_rules_apply_before_any_clone(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        for bad in ("http://git.example.org/x.git", "https://user:token@git.example.org/x.git",
                    "https://git.example.org/x.git?x=1", "https://git.example.org/../x.git", "file:///tmp/x",
                    "https://git.example.org/x.git\\evil"):
            listed = await http.get(f"{BASE}/gallery", params={"source": bad})
            assert listed.status_code == 422 and listed.json()["code"] == "INVALID_GIT_URL", bad
            status, problem = await start(http, "pulse", source=bad)
            assert (status, problem["code"]) == (422, "INVALID_GIT_URL"), bad
        assert source.control["calls"] == []


async def test_preview_serves_whitelisted_bitmaps_only(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        await gallery_view(http)
        image = await http.get(f"{BASE}/gallery/pulse/preview", params={"source": URL})
        assert image.status_code == 200 and image.content == PNG
        assert image.headers["content-type"].startswith("image/png")
        assert image.headers["cache-control"] == "private, max-age=3600"
        missing = await http.get(f"{BASE}/gallery/cycling/preview", params={"source": URL})
        assert (missing.status_code, missing.json()["code"]) == (404, "NO_PREVIEW")
        unknown = await http.get(f"{BASE}/gallery/nope/preview", params={"source": URL})
        assert (unknown.status_code, unknown.json()["code"]) == (404, "NOT_FOUND_IN_SOURCE")
        assert source.control["calls"] == [URL]


# ------------------------------------------------------------------ installing


async def test_install_reads_two_blobs_and_activates_atomically(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        await gallery_view(http)
        status, running = await start(http, "pulse")
        assert status == 202 and running["state"] == "running"
        assert running["stages"] == dict.fromkeys(("fetch", "validate", "activate"), "waiting")
        assert (running["kind"], running["scene"], running["error"], running["version"]) == ("install", "pulse", None, None)
        done = await poll(http, running["id"])
        assert done["state"] == "succeeded" and done["version"] == "1.0.0"
        assert done["stages"] == dict.fromkeys(("fetch", "validate", "activate"), "passed")
        # Exactly two files land, read-only, with the source bytes verbatim.
        directory = isolated_home / "scenes" / "pulse"
        assert sorted(path.name for path in directory.iterdir()) == ["manifest.json", "scene.mjs"]
        assert (directory / "scene.mjs").read_text(encoding="utf-8") == CODE
        assert (directory / "manifest.json").read_text(encoding="utf-8") == _manifest("pulse", name="脉冲")
        assert all(path.stat().st_mode & 0o777 == 0o400 for path in directory.iterdir())
        record = _record(isolated_home, "pulse")
        assert (record["source"], record["commit"], record["version"]) == (URL, source.head, "1.0.0")
        assert record["digest"] == {"manifest": _sha(_manifest("pulse", name="脉冲")), "code": _sha(CODE)}
        assert record["installedAt"]
        # Nothing else appears under the scenes dir: no staging, no backup, no stray files.
        assert _visible(isolated_home) == ["pulse"]
        assert _hidden(isolated_home) == [".gallery", ".installed.json"]
        # The clone is shared: one fetch for the listing, none for the install.
        assert source.control["calls"] == [URL]
        listed = (await http.get(BASE)).json()
        assert listed == {"scenes": [{
            "id": "pulse", "name": "脉冲", "version": "1.0.0", "maxActors": 18, "renderer": "canvas2d",
            "managed": "gallery", "source": URL, "installedAt": record["installedAt"],
        }]}
        code = await http.get(f"{BASE}/pulse/code")
        assert code.status_code == 200 and code.text == CODE
        # The gallery row carries when the managed scene was installed.
        row = {row["id"]: row for row in (await gallery_view(http))["items"]}["pulse"]
        assert (row["installed"], row["installedAt"], row["managed"], row["state"]) == (
            True, record["installedAt"], "gallery", "installed")


async def test_missing_git_is_reported_as_its_own_problem(isolated_home, source, monkeypatch):
    async def no_git(cwd: Path, *args: str, **kwargs) -> bytes:
        raise connector_git.ConnectorError("GIT_UNAVAILABLE", 503)

    monkeypatch.setattr(connector_git, "_git", no_git)
    async with server.app.router.lifespan_context(server.app), client() as http:
        body = await gallery_view(http)
        assert (body["commit"], body["error"]["code"]) == (None, "GIT_UNAVAILABLE")
        status, problem = await start(http, "pulse")
        assert (status, problem["code"]) == (503, "GIT_UNAVAILABLE")
        missing = await http.get(f"{BASE}/gallery/pulse/preview", params={"source": URL})
        assert (missing.status_code, missing.json()["code"]) == (503, "GIT_UNAVAILABLE")
        assert source.control["calls"] == []


async def test_install_rejects_a_digest_mismatch_and_leaves_nothing(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        failed = await install_ok(http, "cycling")
        assert failed["state"] == "failed" and failed["error"]["code"] == "DIGEST_MISMATCH"
        assert failed["stages"] == {"fetch": "passed", "validate": "failed", "activate": "waiting"}
        assert _visible(isolated_home) == []
        assert _hidden(isolated_home) == [".gallery"]
        assert not (isolated_home / "scenes" / ".installed.json").exists()


@pytest.mark.parametrize("fault", ["symlink", "missing", "bad_utf8", "directory"])
async def test_unreadable_source_files_are_refused_before_activation(isolated_home, source, fault):
    if fault == "symlink":
        (source.repo / "plugins/pulse/scene.mjs").unlink()
        os.symlink("/etc/hosts", source.repo / "plugins/pulse/scene.mjs")
        expected, stage = "INVALID_SOURCE_FILES", "fetch"
    elif fault == "directory":
        (source.repo / "plugins/pulse/scene.mjs").unlink()
        source.write("plugins/pulse/scene.mjs/keep", "x")
        expected, stage = "INVALID_SOURCE_FILES", "fetch"
    elif fault == "missing":
        (source.repo / "plugins/pulse/scene.mjs").unlink()
        expected, stage = "INVALID_SOURCE_FILES", "fetch"
    else:
        source.write("plugins/pulse/manifest.json", b"\xff\xfe{not utf-8}")
        expected, stage = "INVALID_MANIFEST", "validate"
    source.commit(fault)
    async with server.app.router.lifespan_context(server.app), client() as http:
        failed = await install_ok(http, "pulse")
        assert failed["state"] == "failed" and failed["error"]["code"] == expected
        assert failed["stages"][stage] == "failed" and failed["stages"]["activate"] == "waiting"
        assert _visible(isolated_home) == []


async def test_install_refuses_unknown_incompatible_and_built_in_ids(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        status, problem = await start(http, "nope")
        assert (status, problem["code"]) == (404, "NOT_FOUND_IN_SOURCE")
        status, problem = await start(http, "nebula")
        assert (status, problem["code"]) == (422, "UNSUPPORTED_API")
        status, problem = await start(http, "orbit")
        assert (status, problem["code"]) == (409, "ID_CONFLICT")
        missing = await http.get(f"{BASE}/installations/does-not-exist")
        assert (missing.status_code, missing.json()["code"]) == (404, "JOB_NOT_FOUND")
        assert source.control["calls"] == [URL]
        assert _visible(isolated_home) == []


async def test_update_swaps_when_valid_and_keeps_the_previous_scene_when_not(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        await install_ok(http, "pulse")
        # The gallery publishes 1.1.0.
        code_v2 = CODE + "// 1.1.0\n"
        manifest_v2 = _manifest("pulse", name="脉冲", version="1.1.0")
        source.write("plugins/pulse/manifest.json", manifest_v2)
        source.write("plugins/pulse/scene.mjs", code_v2)
        source.write("gallery.json", _index(
            _row("pulse", name="脉冲", version="1.1.0", sha256={"manifest": _sha(manifest_v2), "code": _sha(code_v2)}),
            _row("cycling"), _row("orbit"), _row("nebula", renderer="webgl", minHostApi=2),
        ))
        released = source.commit("release 1.1.0")
        rows = {row["id"]: row for row in (await fresh_view(http))["items"]}
        assert (rows["pulse"]["state"], rows["pulse"]["version"], rows["pulse"]["installedVersion"]) == ("update", "1.1.0", "1.0.0")
        updated = await install_ok(http, "pulse")
        assert (updated["kind"], updated["state"], updated["version"]) == ("update", "succeeded", "1.1.0")
        assert (isolated_home / "scenes" / "pulse" / "scene.mjs").read_text(encoding="utf-8") == code_v2
        assert _record(isolated_home, "pulse")["commit"] == released
        assert _visible(isolated_home) == ["pulse"]
        assert _hidden(isolated_home) == [".gallery", ".installed.json"]
        # A broken release is refused and the working 1.1.0 stays in place.
        broken = b'{"apiVersion": 1, "id": "pulse", "name": "x", "version": "1.2.0", "renderer": "canvas2d", "entry": "scene.mjs", "maxActors": 999}'
        source.write("plugins/pulse/manifest.json", broken)
        source.write("gallery.json", _index(
            _row("pulse", name="脉冲", version="1.2.0", sha256={"manifest": _sha(broken), "code": _sha(code_v2)}),
            _row("cycling"), _row("orbit"), _row("nebula", renderer="webgl", minHostApi=2),
        ))
        source.commit("broken release")
        await fresh_view(http)
        failed = await install_ok(http, "pulse")
        assert failed["kind"] == "update" and failed["error"]["code"] == "INVALID_MANIFEST"
        assert (isolated_home / "scenes" / "pulse" / "scene.mjs").read_text(encoding="utf-8") == code_v2
        assert json.loads((isolated_home / "scenes" / "pulse" / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.1.0"
        assert _record(isolated_home, "pulse")["version"] == "1.1.0"
        assert _visible(isolated_home) == ["pulse"]
        assert (await http.get(f"{BASE}/pulse/code")).text == code_v2


async def test_a_manual_scene_is_kept_until_the_user_takes_it_over(isolated_home, source):
    manual = _install_manual(isolated_home, "pulse", code="export default 1;\n", extra="notes.txt")
    async with server.app.router.lifespan_context(server.app), client() as http:
        status, problem = await start(http, "pulse")
        assert (status, problem["code"]) == (409, "ID_CONFLICT")
        assert sorted(path.name for path in manual.iterdir()) == ["manifest.json", "notes.txt", "scene.mjs"]
        assert (manual / "scene.mjs").read_text(encoding="utf-8") == "export default 1;\n"
        rows = {row["id"]: row for row in (await gallery_view(http))["items"]}
        assert (rows["pulse"]["state"], rows["pulse"]["managed"]) == ("installed", "manual")
        assert (await http.get(BASE)).json() == {"scenes": [
            {"id": "pulse", "name": "Scene pulse", "version": "1.0.0", "maxActors": 18, "renderer": "canvas2d"}]}
        taken = await install_ok(http, "pulse", takeover=True)
        assert (taken["kind"], taken["state"]) == ("install", "succeeded")
        assert sorted(path.name for path in manual.iterdir()) == ["manifest.json", "scene.mjs"]
        assert (manual / "scene.mjs").read_text(encoding="utf-8") == CODE
        assert _record(isolated_home, "pulse")["source"] == URL
        assert _visible(isolated_home) == ["pulse"]


async def test_default_source_is_the_official_gallery(isolated_home, source):
    async with server.app.router.lifespan_context(server.app), client() as http:
        response = await http.post(f"{BASE}/installations", json={"id": "pulse"})
        assert response.status_code == 202, response.text
        assert (await poll(http, response.json()["id"]))["state"] == "succeeded"
        assert source.control["calls"] == [DEFAULT_SOURCE]
        assert _record(isolated_home, "pulse")["source"] == DEFAULT_SOURCE
        assert (await http.get(f"{BASE}/gallery")).json()["label"] == "Ginno Animation Gallery"


async def test_one_scene_installs_once_at_a_time_and_cancel_leaves_nothing(isolated_home, source):
    gate = asyncio.Event()
    async with server.app.router.lifespan_context(server.app), client() as http:
        await gallery_view(http)
        source.control["plugin_gate"] = gate   # from here on every plugin file read waits
        status, first = await start(http, "pulse")
        assert status == 202
        await asyncio.sleep(0.05)
        status, problem = await start(http, "pulse")
        assert (status, problem["code"]) == (409, "INSTALL_IN_PROGRESS")
        cancelled = await http.delete(f"{BASE}/installations/{first['id']}")
        assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
        assert cancelled.json()["error"]["code"] == "CANCELLED"
        assert _visible(isolated_home) == []
        assert not (isolated_home / "scenes" / ".installed.json").exists()
        source.control["plugin_gate"] = None
        gate.set()
        assert (await install_ok(http, "pulse"))["state"] == "succeeded"


# ------------------------------------------------------------------ uninstalling


async def test_uninstall_removes_the_directory_and_its_record(isolated_home, source):
    manual = _install_manual(isolated_home, "rain")
    async with server.app.router.lifespan_context(server.app), client() as http:
        await install_ok(http, "pulse")
        built_in = await http.delete(f"{BASE}/orbit")
        assert (built_in.status_code, built_in.json()["code"]) == (400, "BUILT_IN_SCENE")
        removed = await http.delete(f"{BASE}/pulse")
        assert removed.status_code == 200 and removed.json() == {"ok": True, "id": "pulse", "managed": True}
        assert not (isolated_home / "scenes" / "pulse").exists()
        assert "pulse" not in json.loads((isolated_home / "scenes" / ".installed.json").read_text(encoding="utf-8"))["scenes"]
        again = await http.delete(f"{BASE}/pulse")
        assert (again.status_code, again.json()["code"]) == (404, "SCENE_NOT_FOUND")
        assert (await http.delete(f"{BASE}/rain")).json()["managed"] is False
        assert not manual.exists()
        assert (await http.get(BASE)).json()["scenes"] == []
        assert _visible(isolated_home) == [] and _hidden(isolated_home) == [".gallery", ".installed.json"]
