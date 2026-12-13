"""API tests for /api/scenes — external session scenes (protocol v1).

The scenes dir is user-writable input: every refusal below must skip that one
scene (or 404 its code) without affecting the others, and must never serve a
byte from outside ``$GINNO_HOME/scenes``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ginno_runtime import scenes

pytestmark = pytest.mark.api

CODE = "export default function create() { return { mount() {}, resize() {}, update() {}, render() {}, destroy() {} } }\n"


def _manifest(scene_id: str, **patch) -> str:
    data = {"apiVersion": 1, "id": scene_id, "name": f"Scene {scene_id}", "version": "1.0.0",
            "renderer": "canvas2d", "entry": "scene.mjs", "maxActors": 18}
    data.update(patch)
    return json.dumps(data)


def _install(root: Path, scene_id: str, manifest: str | None = _manifest, code: str | bytes | None = CODE) -> Path:
    directory = root / scene_id
    directory.mkdir(parents=True)
    if manifest is not None:
        (directory / "manifest.json").write_text(manifest(scene_id) if manifest is _manifest else manifest)
    if code is None and scene_id == "foldercode":
        (directory / "scene.mjs").mkdir()
    elif isinstance(code, bytes):
        (directory / "scene.mjs").write_bytes(code)
    elif code is not None:
        (directory / "scene.mjs").write_text(code)
    return directory


def _root() -> Path:
    return scenes.scenes_dir()


def test_lists_nothing_when_the_directory_is_absent(client):
    response = client.get("/api/scenes")
    assert response.status_code == 200
    assert response.json() == {"scenes": []}
    assert client.get("/api/scenes/aquarium/code").status_code == 404


def test_lists_installable_scenes_sorted_and_serves_their_code_verbatim(client):
    _install(_root(), "town", manifest=_manifest("town", name="  像素小镇  ", version="0.2.1", maxActors=30, author="me"))
    _install(_root(), "aquarium")
    response = client.get("/api/scenes")
    assert response.json() == {"scenes": [
        {"id": "aquarium", "name": "Scene aquarium", "version": "1.0.0", "maxActors": 18, "renderer": "canvas2d"},
        {"id": "town", "name": "像素小镇", "version": "0.2.1", "maxActors": 30, "renderer": "canvas2d"},
    ]}
    code = client.get("/api/scenes/aquarium/code")
    assert code.status_code == 200
    assert code.text == CODE
    # Served as inert text: never a content type a browser would execute.
    assert code.headers["content-type"].startswith("text/plain")
    assert code.headers["x-content-type-options"] == "nosniff"
    assert code.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("scene_id, manifest, code, reason", [
    ("broken", "{not json", CODE, "manifest is not valid JSON"),
    ("array", "[]", CODE, "manifest is not an object"),
    ("future", _manifest("future", apiVersion=2), CODE, "unsupported apiVersion"),
    ("boolver", _manifest("boolver", apiVersion=True), CODE, "unsupported apiVersion"),
    ("renamed", _manifest("other"), CODE, "manifest id does not match the directory"),
    ("raytrace", _manifest("raytrace", renderer="raytracer"), CODE, "unsupported renderer or entry"),
    ("boolrenderer", _manifest("boolrenderer", renderer=True), CODE, "unsupported renderer or entry"),
    ("entry", _manifest("entry", entry="main.js"), CODE, "unsupported renderer or entry"),
    ("untitled", _manifest("untitled", name="   "), CODE, "invalid name"),
    ("longname", _manifest("longname", name="x" * 81), CODE, "invalid name"),
    ("noversion", _manifest("noversion", version="1.0"), CODE, "invalid version"),
    ("zeroversion", _manifest("zeroversion", version="v1.0.0"), CODE, "invalid version"),
    ("nocapacity", _manifest("nocapacity", maxActors="18"), CODE, "invalid maxActors"),
    ("empty", _manifest("empty", maxActors=0), CODE, "invalid maxActors"),
    ("huge", _manifest("huge", maxActors=61), CODE, "invalid maxActors"),
    ("floats", _manifest("floats", maxActors=12.5), CODE, "invalid maxActors"),
    ("nocode", _manifest("nocode"), None, "scene.mjs is missing"),
    ("utf16", _manifest("utf16"), b"\x00\xff\xfe", "scene.mjs cannot be read"),
    ("foldercode", _manifest("foldercode"), None, "scene.mjs is not a regular file"),
])
def test_skips_a_scene_that_fails_validation_without_breaking_the_rest(
        client, scene_id, manifest, code: str | bytes | None, reason):
    _install(_root(), scene_id, manifest=manifest, code=code)
    _install(_root(), "fine")
    assert client.get("/api/scenes").json() == {"scenes": [
        {"id": "fine", "name": "Scene fine", "version": "1.0.0", "maxActors": 18, "renderer": "canvas2d"}]}
    assert client.get(f"/api/scenes/{scene_id}/code").status_code == 404
    # The reason comes from the scanner, which the API keeps out of its payload.
    found, skipped = scenes.scan_scenes()
    assert found[0]["id"] == "fine"
    assert skipped == [{"id": scene_id, "reason": reason}]


def test_refuses_oversized_manifest_and_code(client):
    head = "export default 1;//"
    _install(_root(), "bigmanifest", manifest=_manifest("bigmanifest", note="x" * (scenes.MANIFEST_MAX_BYTES + 1)))
    _install(_root(), "bigcode", code=head + "x" * scenes.CODE_MAX_BYTES)
    _install(_root(), "fits", code=head + "x" * (scenes.CODE_MAX_BYTES - len(head)))
    # Exactly at the cap is fine; one byte over is not.
    assert [scene["id"] for scene in client.get("/api/scenes").json()["scenes"]] == ["fits"]
    assert len(client.get("/api/scenes/fits/code").content) == scenes.CODE_MAX_BYTES
    assert client.get("/api/scenes/bigcode/code").status_code == 404
    _, skipped = scenes.scan_scenes()
    # Sorted by id: bigcode before bigmanifest.
    assert skipped == [{"id": "bigcode", "reason": "scene.mjs is too large"},
                       {"id": "bigmanifest", "reason": "manifest.json is too large"}]


def test_never_serves_a_symlink_or_anything_outside_the_scenes_dir(client, tmp_path):
    root = _root()
    root.mkdir()
    outside = tmp_path / "outside"
    _install(outside, "linked")
    secret = tmp_path / "secret.js"
    secret.write_text("export default 1;")
    (root / "linked").symlink_to(outside / "linked", target_is_directory=True)
    _install(root, "swap")
    (root / "swap" / "scene.mjs").unlink()
    (root / "swap" / "scene.mjs").symlink_to(secret)
    assert client.get("/api/scenes").json() == {"scenes": []}
    for scene_id in ("linked", "swap"):
        assert client.get(f"/api/scenes/{scene_id}/code").status_code == 404
    _, skipped = scenes.scan_scenes()
    assert [entry["reason"] for entry in skipped] == [
        "scene directory is missing or a symlink", "scene.mjs is not a regular file"]
    assert "export default 1;" not in client.get("/api/scenes/linked/code").text


@pytest.mark.parametrize("scene_id", ["orbit", "Orbit", "a b", "", "a/b", "..", "scenes", "a" * 49, "-lead", "1abc"])
def test_rejects_ids_that_are_malformed_or_belong_to_builtins(client, scene_id):
    assert client.get(f"/api/scenes/{scene_id}/code").status_code in (404, 422)


def test_lists_a_webgl_scene_so_a_three_js_plugin_can_install(client):
    # Protocol v2: the scene owns a WebGL context inside the sandbox worker.
    _install(_root(), "cycling", code="import * as T from 'three'; export default T;")
    expected = {"id": "cycling", "name": "Scene cycling", "version": "1.0.0", "maxActors": 18}
    assert client.get("/api/scenes").json() == {"scenes": [dict(expected, renderer="canvas2d")]}
    (_root() / "cycling" / "manifest.json").write_text(_manifest("cycling", renderer="webgl", name="自行车赛道"))
    assert client.get("/api/scenes").json() == {"scenes": [dict(expected, name="自行车赛道", renderer="webgl")]}
    assert client.get("/api/scenes/cycling/code").status_code == 200


def test_an_external_directory_cannot_shadow_a_builtin_scene(client):
    _install(_root(), "orbit")
    assert client.get("/api/scenes").json() == {"scenes": []}
    assert client.get("/api/scenes/orbit/code").status_code == 404


def test_ignores_entries_whose_names_are_not_scene_ids(client):
    root = _root()
    root.mkdir()
    (root / "README.md").write_text("x")
    (root / "_hidden").mkdir()
    (root / "_hidden" / "manifest.json").write_text(_manifest("_hidden"))
    assert client.get("/api/scenes").json() == {"scenes": []}
    assert client.get("/api/scenes/_hidden/code").status_code == 404


def test_scans_the_configured_home_not_the_real_one(client, tmp_path, monkeypatch):
    _install(tmp_path / "elsewhere" / "scenes", "elsewhere")
    assert client.get("/api/scenes").json() == {"scenes": []}
    monkeypatch.setenv("GINNO_HOME", str(tmp_path / "elsewhere"))
    assert [scene["id"] for scene in client.get("/api/scenes").json()["scenes"]] == ["elsewhere"]
