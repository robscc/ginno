"""Registered background commands: list, validate, replace, and tolerate a
malformed ``background_tasks`` section."""

from __future__ import annotations

import json

import pytest

from ginno_runtime import paths, settings_store
from ginno_runtime.tasks import store

pytestmark = pytest.mark.api

_URL = "/api/settings/background-tasks/shell-handoff-commands"


@pytest.fixture
def repo(tmp_path):
    directory = tmp_path / "repo"
    directory.mkdir()
    return str(directory.resolve())


def _put(client, commands, revision=0):
    return client.put(_URL, json={"commands": commands, "ifRevision": revision})


def _section():
    return json.loads(paths.settings_path().read_text())["background_tasks"]


def test_replace_validates_and_keeps_neighbours(client, repo, monkeypatch):
    other = store.config()["retention_days"]
    assert client.get(_URL).json() == {"commands": {}, "revision": 0}

    rejected = _put(client, {repo: ["make test", "make deploy"], "/nope": ["make test"]})
    assert rejected.status_code == 422
    assert rejected.json()["errors"] == [
        {"cwd": repo, "command": "make deploy", "error": "unsupported_command"},
        {"cwd": "/nope", "command": "", "error": "invalid_directory"},
    ]
    assert "background_tasks" not in json.loads(paths.settings_path().read_text())

    assert _put(client, {repo: ["make test", "pnpm -C apps/web build"]}).json() == {
        "commands": {repo: ["make test", "pnpm -C apps/web build"]}, "revision": 1,
    }
    assert client.get(_URL).json()["revision"] == 1

    stale = _put(client, {repo: ["make test"]})
    assert stale.status_code == 409
    assert stale.json()["current"]["revision"] == 1
    assert store.config()["retention_days"] == other

    removed = _put(client, {}, revision=1)
    assert removed.json() == {"commands": {}, "revision": 2}
    assert _section()["shell_handoff_commands"] == {}
    # An identical list is a no-op: the file is not rewritten.
    writes = []
    monkeypatch.setattr(settings_store, "_atomic_write_locked", lambda data: writes.append(data))
    assert _put(client, {}, revision=2).json() == {"commands": {}, "revision": 2}
    assert writes == []


def test_registration_is_what_makes_a_command_handoffable(client, repo, monkeypatch):
    from ginno_runtime.tools.shell_handoff import admissible, allowed

    monkeypatch.setattr("sys.argv", ["ginno"])
    assert admissible(repo, "cargo test") and not allowed(repo, "cargo test")
    assert _put(client, {repo: ["cargo test"]}).status_code == 200
    assert allowed(repo, "cargo test")
    assert not allowed(repo, "cargo test --release")


def test_entries_are_stored_under_the_canonical_directory(client, repo, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(repo)
    assert _put(client, {f"{link}/": ["make test"]}).json() == {"commands": {repo: ["make test"]}, "revision": 1}
    assert client.get(_URL).json()["commands"] == {repo: ["make test"]}
    assert _section()["shell_handoff_commands"] == {repo: ["make test"]}


def test_malformed_section_is_reported_empty_and_repaired_on_save(client, repo):
    paths.settings_path().write_text(json.dumps({
        "theme": "dark", "background_tasks": {"shell_handoff_commands": {
            "/gone": "make test", repo: ["make test", 3, None, "make test"], "": ["make test"],
        }, "max_concurrent": 5, "shell_handoff_revision": -4},
    }))
    assert client.get(_URL).json() == {"commands": {repo: ["make test"]}, "revision": 0}
    assert store.config()["shell_handoff_commands"] == {
        "/gone": "make test", repo: ["make test", 3, None, "make test"], "": ["make test"],
    }
    assert _put(client, {repo: ["cargo test"]}).status_code == 200
    saved = json.loads(paths.settings_path().read_text())
    assert saved["theme"] == "dark"
    assert saved["background_tasks"] == {
        "shell_handoff_commands": {repo: ["cargo test"]}, "shell_handoff_revision": 1, "max_concurrent": 5,
    }


def test_corrupt_settings_are_never_overwritten(client, repo):
    paths.settings_path().write_text("{not json")
    for response in (client.get(_URL), _put(client, {repo: ["make test"]})):
        assert response.status_code == 409
        assert response.json()["error"] == "settings_corrupt"
    assert paths.settings_path().read_text() == "{not json"


def test_write_failure_is_reported(client, repo, monkeypatch):
    def fail(*args, **kwargs):
        raise settings_store.SettingsWriteError("disk full", str(paths.settings_path()))

    monkeypatch.setattr(settings_store, "_atomic_write_locked", fail)
    response = _put(client, {repo: ["make test"]})
    assert response.status_code == 500
    assert response.json()["error"] == "write_failed"
