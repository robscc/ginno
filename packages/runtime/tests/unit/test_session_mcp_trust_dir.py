"""Session MCP trust-directory policy and local credential validation."""

import json
import os
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.api.sessions.crud import CreateSessionRequest, create_session
from ginno_runtime.mcp import session as mcp
from ginno_runtime.tools.builtin import build_builtin_tools

pytestmark = pytest.mark.unit
URL = "https://knowledge.example.com/mcp"


@pytest.fixture
def refs():
    return mcp.validate_servers([mcp.SessionMCPServer(name="knowledge", transport="http", url=URL)])


def write_trust(directory: Path, **policy) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "session-trust.json"
    file.write_text(json.dumps(policy))
    file.chmod(0o600)


def write_credentials(directory: Path, value: str) -> Path:
    credentials = directory / "session-credentials"
    credentials.mkdir(mode=0o700)
    file = credentials / "knowledge-token"
    file.write_text(value + "\n", encoding="utf-8")
    file.chmod(0o600)
    return file


@pytest.fixture
def trust_dir(tmp_path):
    root = tmp_path / "approved"
    directory = root / "task"
    directory.mkdir(parents=True)
    write_trust(paths.session_mcp_trust_path().parent, directories=[str(root)])
    return directory


@pytest.fixture
def grants():
    return {"knowledge": {"url": URL, "header_refs": {"Knowledge-Token": "knowledge-token"}}}


@pytest.mark.skipif(os.name != "posix", reason="directory overrides require POSIX file access")
def test_trust_dir_accepts_allowlisted_root_and_canonical_child(trust_dir, refs):
    assert mcp.validate_trust_dir(str(trust_dir.parent), refs) == str(trust_dir.parent.resolve())
    alias = trust_dir.parent / "alias"
    alias.symlink_to(trust_dir, target_is_directory=True)
    assert mcp.validate_trust_dir(str(alias), refs) == str(trust_dir.resolve())


@pytest.mark.parametrize("directories", [None, [], "not-a-list", [None]])
def test_empty_or_invalid_allowlist_rejects_override(trust_dir, refs, directories):
    policy = {} if directories is None else {"directories": directories}
    write_trust(paths.session_mcp_trust_path().parent, **policy)
    # An override file has no authority to extend the global allowlist.
    write_trust(trust_dir, directories=[str(trust_dir)], servers={"knowledge": {"url": URL}})
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp.validate_trust_dir(str(trust_dir), refs)
    assert (error.value.status, error.value.code) == (422, "trust_dir_not_allowed")


@pytest.mark.skipif(os.name != "posix", reason="directory overrides require POSIX file access")
@pytest.mark.parametrize("kind", ["outside", "traversal", "symlink", "relative", "missing", "file"])
def test_unapproved_directory_is_rejected(tmp_path, trust_dir, refs, kind):
    outside = tmp_path / "approved-but-outside"
    outside.mkdir()
    link = trust_dir.parent / "escape"
    link.symlink_to(outside, target_is_directory=True)
    file = trust_dir / "regular-file"
    file.touch()
    candidates = {
        "outside": outside,
        "traversal": trust_dir / ".." / ".." / outside.name,
        "symlink": link,
        "relative": Path("approved/task"),
        "missing": trust_dir / "missing-dir",
        "file": file,
    }
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp.validate_trust_dir(str(candidates[kind]), refs)
    assert (error.value.status, error.value.code) == (422, "trust_dir_not_allowed")


@pytest.mark.parametrize("mcp_config", [{}, {"mcp_servers": []}])
async def test_create_requires_servers_when_using_trust_dir(trust_dir, mcp_config):
    req = CreateSessionRequest(project_slug="default", workspace="", mcp_trust_dir=str(trust_dir), **mcp_config)
    with pytest.raises(mcp.SessionMCPError) as error:
        await create_session(req)
    assert error.value.status == 422
    assert error.value.body()["issues"] == [{"field": "mcp_trust_dir", "code": "requires_mcp_servers"}]
    assert not paths.project_sessions_dir("default").exists()


@pytest.mark.skipif(os.name != "posix", reason="credential validation requires POSIX file modes")
def test_missing_override_uses_global_grants_and_credentials(trust_dir, refs, grants):
    global_dir = paths.session_mcp_trust_path().parent
    write_trust(global_dir, directories=[str(trust_dir.parent)], servers=grants)
    write_credentials(global_dir, "global fixture value").chmod(0o400)
    write_credentials(trust_dir, "override fixture value")
    canonical = mcp.validate_trust_dir(str(trust_dir), refs)
    config, = mcp._configs(refs, canonical)
    assert config.headers == {"knowledge-token": "global fixture value"}
    # An existing override is authoritative even if it has no grants.
    write_trust(trust_dir, servers={})
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs(refs, canonical)
    assert (error.value.status, error.value.code) == (403, "endpoint_not_trusted")


@pytest.mark.skipif(os.name != "posix", reason="credential validation requires POSIX file modes")
@pytest.mark.parametrize("mode", [0o644, 0o400])
def test_override_credential_requires_mode_0600(trust_dir, refs, grants, mode):
    write_trust(trust_dir, servers=grants)
    credential = write_credentials(trust_dir, "override fixture value")
    credential.chmod(mode)
    # Report the invalid credential even when another requested endpoint lacks a grant.
    refs.append(mcp.ServerRef(name="unlisted", endpoint_id=refs[0].endpoint_id))
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs(refs, str(trust_dir.resolve()))
    assert error.value.status == 502
    assert error.value.issues[0].code == "local_credentials_or_grant_invalid"


@pytest.mark.skipif(os.name != "posix", reason="credential validation requires POSIX file access")
@pytest.mark.parametrize("violation", [
    "trust-link", "dangling-trust-link", "credential-dir-link", "credential-link", "malformed-trust",
    "writable-trust", "reserved-header", "invalid-header", "multiline", "non-ascii",
])
def test_invalid_local_grants_do_not_fall_back(trust_dir, refs, grants, violation):
    global_dir = paths.session_mcp_trust_path().parent
    write_trust(global_dir, directories=[str(trust_dir.parent)], servers=grants)
    global_credential = write_credentials(global_dir, "global fixture value")
    write_trust(trust_dir, servers=grants)
    trust_file = trust_dir / "session-trust.json"
    if violation in {"trust-link", "dangling-trust-link"}:
        trust_file.unlink()
        target = paths.session_mcp_trust_path() if violation == "trust-link" else trust_dir / "missing.json"
        trust_file.symlink_to(target)
    elif violation == "credential-dir-link":
        (trust_dir / "session-credentials").symlink_to(global_credential.parent, target_is_directory=True)
    elif violation == "credential-link":
        file = write_credentials(trust_dir, "override fixture value")
        file.unlink()
        file.symlink_to(global_credential)
    elif violation == "malformed-trust":
        trust_file.write_text("{")
    elif violation == "writable-trust":
        trust_file.chmod(0o666)
    elif violation in {"reserved-header", "invalid-header"}:
        header = "Cookie" if violation == "reserved-header" else "Invalid Header"
        grants["knowledge"]["header_refs"] = {header: "knowledge-token"}
        write_trust(trust_dir, servers=grants)
        write_credentials(trust_dir, "override fixture value")
    else:
        write_credentials(trust_dir, "line a\nline b" if violation == "multiline" else "非 ASCII")
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs(refs, str(trust_dir.resolve()))
    assert error.value.status == 502
    assert error.value.issues[0].code == "local_credentials_or_grant_invalid"


@pytest.mark.skipif(os.name != "posix", reason="directory overrides require POSIX file access")
def test_persisted_trust_dir_cannot_redirect_inside_allowlist(trust_dir, refs, grants):
    canonical = mcp.validate_trust_dir(str(trust_dir), refs)
    destination = trust_dir.parent / "other-task"
    trust_dir.rename(destination)
    write_trust(destination, servers=grants)
    write_credentials(destination, "other fixture value")
    trust_dir.symlink_to(destination, target_is_directory=True)
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs(refs, canonical)
    assert (error.value.status, error.value.code) == (422, "trust_dir_not_allowed")


@pytest.mark.parametrize("python_walk", [False, True], ids=["ripgrep", "python"])
def test_file_tools_protect_trust_config_after_allowlist_change(tmp_path_factory, monkeypatch, grants, python_walk):
    if python_walk:
        monkeypatch.setattr("ginno_runtime.tools.builtin._grep_via_rg", lambda *args, **kwargs: None)
    external = tmp_path_factory.mktemp("mcp-outside-runtime")
    directory = external / "approved" / "task"
    write_trust(directory, servers=grants)
    credential = write_credentials(directory, "sensitive fixture value")
    trust_file = directory / "session-trust.json"
    notes = directory / "task-notes.txt"
    notes.write_text("visible fixture value")
    tools = {tool.name: tool for tool in build_builtin_tools(str(external))}
    assert tools["read_file"].invoke({"path": str(trust_file)}) == trust_file.read_text()

    write_trust(paths.session_mcp_trust_path().parent, directories=[str(directory.parent)])
    for file in (trust_file, credential):
        assert tools["read_file"].invoke({"path": str(file)}).startswith("[error]")
        assert tools["write_file"].invoke({"path": str(file), "content": "replacement"}).startswith("[error]")
    uppercase = trust_file.with_name("SESSION-TRUST.JSON")
    assert tools["write_file"].invoke({"path": str(uppercase), "content": "replacement"}).startswith("[error]")
    grep = tools["grep_files"].invoke({"pattern": "fixture value|knowledge.example.com"})
    assert "visible fixture value" in grep
    assert "sensitive fixture value" not in grep and "knowledge.example.com" not in grep
    glob = tools["glob_files"].invoke({"pattern": "*"})
    assert "task-notes.txt" in glob
    assert "session-trust.json" not in glob and "knowledge-token" not in glob
