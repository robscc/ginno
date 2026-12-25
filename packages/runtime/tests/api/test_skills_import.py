"""API tests for POST /skills/import-dir (batch import from a directory)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.api


def _skill_dir(root: Path, name: str, md_name: str, desc: str, extra: dict[str, str] | None = None):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / md_name).write_text(
        f"---\nname: {name}\ndescription: {desc}\ntrigger: both\n---\n\n# {name}\n\nbody\n",
        encoding="utf-8",
    )
    for fn, content in (extra or {}).items():
        (d / fn).write_text(content, encoding="utf-8")
    return d


def test_import_dir_copies_skills_and_extras(isolated_home, client, tmp_path):
    src = tmp_path / "src_skills"
    _skill_dir(src, "alpha", "SKILL.md", "alpha desc")
    _skill_dir(src, "beta", "skill.md", "beta desc (lowercase md)")  # lowercase skill.md
    _skill_dir(src, "gamma", "SKILL.md", "gamma with script", extra={"run.py": "print(1)\n", "ref.md": "ref"})
    (src / "not-a-skill").mkdir()  # no SKILL.md → skipped from scan

    r = client.post("/api/skills/import-dir", json={"path": str(src)}).json()
    assert r["ok"] is True
    names = {x["name"] for x in r["imported"]}
    assert names == {"alpha", "beta", "gamma"}
    assert r["scanned"] == 3  # not-a-skill excluded (no SKILL.md)

    gskills = isolated_home / "skills"
    # lowercase skill.md is loadable: renamed to SKILL.md on case-sensitive FS,
    # matched directly on case-insensitive FS — both verified via the list endpoint
    assert (gskills / "beta").is_dir()
    # extra files copied
    assert (gskills / "gamma" / "run.py").read_text(encoding="utf-8") == "print(1)\n"
    assert (gskills / "gamma" / "ref.md").exists()

    # and they show up in the list endpoint
    listed = {s["name"] for s in client.get("/api/skills").json()}
    assert {"alpha", "beta", "gamma"} <= listed


def test_import_dir_skip_existing_then_overwrite(isolated_home, client, tmp_path):
    src = tmp_path / "src_skills"
    _skill_dir(src, "alpha", "SKILL.md", "v1")

    r1 = client.post("/api/skills/import-dir", json={"path": str(src)}).json()
    assert {x["name"] for x in r1["imported"]} == {"alpha"}

    # change source, import again without overwrite → skipped
    (src / "alpha" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: v2\n---\n# alpha\n\nnew body\n", encoding="utf-8"
    )
    r2 = client.post("/api/skills/import-dir", json={"path": str(src)}).json()
    assert r2["skipped"] and r2["skipped"][0]["name"] == "alpha"
    assert "new body" not in (isolated_home / "skills" / "alpha" / "SKILL.md").read_text(encoding="utf-8")

    # with overwrite → updated
    r3 = client.post("/api/skills/import-dir", json={"path": str(src), "overwrite": True}).json()
    assert {x["name"] for x in r3["imported"]} == {"alpha"}
    assert "new body" in (isolated_home / "skills" / "alpha" / "SKILL.md").read_text(encoding="utf-8")


def test_import_dir_invalid_path(client):
    assert client.post("/api/skills/import-dir", json={"path": ""}).json()["ok"] is False
    assert client.post("/api/skills/import-dir", json={"path": "/no/such/dir/xyz"}).json()["ok"] is False


def test_import_dir_single_skill_dir(isolated_home, client, tmp_path):
    # path points directly at one skill dir
    _skill_dir(tmp_path, "solo", "SKILL.md", "solo desc")
    r = client.post("/api/skills/import-dir", json={"path": str(tmp_path / "solo")}).json()
    assert {x["name"] for x in r["imported"]} == {"solo"}
    assert (isolated_home / "skills" / "solo" / "SKILL.md").exists()


def test_agent_import_private_raw_and_events(client, isolated_home, monkeypatch, tmp_path_factory):
    from unittest.mock import AsyncMock

    from ginno_runtime.api import config

    notify = AsyncMock()
    monkeypatch.setattr(config, "_push_global_event", notify)
    src = _skill_dir(tmp_path_factory.mktemp("source"), "incoming", "skill.md", "source")
    raw = b"---\r\n# comment\r\nname: private-test\r\ndescription: d\r\ntools: [bash]\r\n---\r\nBODY  \r\n"
    (src / "skill.md").write_bytes(raw)
    (src / "scripts").mkdir()
    (src / "scripts/run").write_bytes(b"original")
    params = {"target": "agent", "agent_id": "research", "path": str(src)}
    url = "/api/skills/import-dir"
    assert client.post(url, json=params).json()["imported"][0]["name"] == "private-test"
    notify.assert_awaited_once_with("skills.changed", {})
    dst = isolated_home / "agents/research/skills/private-test"
    assert (dst / "SKILL.md").read_bytes() == raw
    (src / "scripts/run").write_bytes(b"changed")
    assert client.post(url, json=params).json()["skipped"]
    assert not client.post(url, json={**params, "overwrite": "false"}).json()["ok"]
    assert (dst / "scripts/run").read_bytes() == b"original"
    assert notify.await_count == 1
    assert client.post(url, json={**params, "overwrite": True}).json()["imported"]
    assert (dst / "scripts/run").read_bytes() == b"changed"
    assert notify.await_count == 2
    assert not (isolated_home / "skills/private-test").exists()
    assert not (isolated_home / "agents/dev/skills/private-test").exists()
    view = client.get("/api/agents/research/skills").json()
    assert any(s["raw"] == raw.decode() for s in view["exclusive"])
    assert "private-test" in view["loaded"]["visible"]
    assert "private-test" not in client.get("/api/agents/dev/skills").json()["loaded"]["visible"]
    assert all(s["name"] != "private-test" for s in client.get("/api/skills").json())


def test_agent_import_invalid_request(client, isolated_home):
    src = _skill_dir(isolated_home / "skills", "incoming", "SKILL.md", "d")
    for data in ({"target": "agent"}, {"agent_id": "research"}, {"target": "invalid"},
                 {"target": "agent", "agent_id": "unknown"}, {"target": "agent", "agent_id": "../dev"}):
        result = client.post("/api/skills/import-dir", json={**data, "path": str(src)}).json()
        assert not result["ok"] and result["error"]


def test_agent_install_session_refresh(client, create_session, ws_conv, isolated_home):
    from conftest import events_of, script, script_tool_call

    from ginno_runtime import paths
    from ginno_runtime.testing.fake_model import ScriptedChatModel

    model = ScriptedChatModel(scripts=[])
    sid = create_session(model, agent_id="dev")
    workspace = paths.session_files_dir("default", sid)
    source = _skill_dir(workspace, "session-private", "SKILL.md", "private")
    args = {"target": "agent", "path": str(source)}
    model.scripts.extend([
        script(tool_calls=[script_tool_call("install_skills", args)]),
        script(text="ok"), script(text="next"),
    ])
    with ws_conv(sid) as conv:
        conv.invoke("仅安装到当前智能体")
        events = conv.recv_until("permission.request", "message.end", "error")
        assert events_of(events, "permission.request")[0]["tool"] == "install_skills"
        conv.respond_permission("allow")
        events = conv.recv_until("message.end", "error")
        assert events_of(events, "skills.changed")
        assert (isolated_home / "agents/dev/skills/session-private/SKILL.md").exists(), events_of(events, "tool.end")[0]["content"]
    assert any(s["name"] == "session-private" for s in client.get(f"/api/skills?session_id={sid}").json())
    with ws_conv(sid) as conv:
        conv.invoke("继续")
        updates = events_of(conv.recv_until("message.end", "error"), "context.updated")
        assert any("session-private" in c["summary"] for u in updates for c in u["changes"])


def test_agent_install_gate_is_scoped_and_rechecks_digest(client, isolated_home, tmp_path_factory):
    src = _skill_dir(tmp_path_factory.mktemp("source"), "private-gate", "SKILL.md", "source")
    (src / "SKILL.md").write_text("---\nname: private-gate\ndescription: demo\n---\nbash scripts/install.sh\n")
    (src / "scripts").mkdir()
    (src / "scripts/install.sh").write_text("echo demo")
    result = client.post("/api/skills/import-dir", json={
        "target": "agent", "agent_id": "research", "path": str(src),
    }).json()
    assert result["imported"][0]["requires_confirmation"]
    url = "/api/agents/research/skills"
    view = client.get(url).json()
    assert "private-gate" not in view["loaded"]["visible"]
    info = next(s for s in view["exclusive"] if s["name"] == "private-gate")["integrity"]
    assert info["status"] == "pending"
    confirm = "/api/skills/private-gate/confirm"
    req = {"agent_id": "research", "scope": "agent", "expected_digest": info["digest"]}
    assert not client.post(confirm, json={**req, "expected_digest": "stale"}).json()["ok"]
    assert not client.post(confirm, json={**req, "agent_id": "dev"}).json()["ok"]
    assert client.post(confirm, json=req).json()["ok"]
    assert "private-gate" in client.get(url).json()["loaded"]["visible"]
    assert "private-gate" not in client.get("/api/agents/dev/skills").json()["loaded"]["visible"]
