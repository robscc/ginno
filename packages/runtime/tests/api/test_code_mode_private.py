"""A read-only runtime mount must not expose Code Mode's interpreter state."""

import pytest

from ginno_runtime import context_folders, files, paths
from ginno_runtime.code_mode.store import private_dir
from ginno_runtime.testing.fake_model import script
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.native_result import invoke_native

pytestmark = pytest.mark.api


@pytest.fixture
def state_files():
    ledger = private_dir("fixture") / "state.sqlite3"
    ledger.write_text("private-snapshot fixture needle\n", encoding="utf-8")
    normal = ledger.parent.with_name("visible.txt")
    normal.write_text("visible file fixture needle\n", encoding="utf-8")
    return ledger, normal


@pytest.mark.asyncio
async def test_explicit_runtime_mount_keeps_private_files_out_of_tools(state_files, tmp_path):
    ledger, normal = state_files
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    alias = workspace / "report.txt"
    alias.symlink_to(ledger)
    mounts = [{"path": str(paths.home()), "access": "ro"}]
    tools = {tool.name: tool for tool in build_builtin_tools(str(workspace), context_dirs=mounts)}
    for path in (ledger, alias):
        args = {"path": str(path)}
        assert tools["read_file"].invoke(args).startswith("[error]")
        assert (await invoke_native(tools["read_file"], args, 5)).error
    assert "visible file" in tools["read_file"].invoke({"path": str(normal)})
    for name, pattern in (("glob_files", "*"), ("grep_files", "fixture needle")):
        root = {"root": str(ledger.parent), "pattern": pattern, "include_ignored": True}
        assert (await invoke_native(tools[name], root, 5)).error
        root["root"] = str(normal.parent)
        result = await invoke_native(tools[name], root, 5)
        assert not result.error and "visible.txt" in result.value
        assert "private-snapshot" not in result.value and "state.sqlite3" not in result.value
    alias_path = ledger.parent.with_name("CODE-MODE") / ledger.name
    assert paths.is_code_mode_private_path(alias_path)
    assert not paths.is_code_mode_private_path(normal.parent / "src" / "code-mode" / "note.txt")


def test_private_mount_previews_and_legacy_links_are_blocked(client, create_session, state_files):
    ledger, normal = state_files
    session_id = create_session([script(text="unused")])
    assert context_folders.probe(str(ledger.parent))["ok"] is False
    legacy = context_folders.add_folder(str(ledger.parent))
    mounts, primary = context_folders.resolve_session_dirs([legacy["id"]], legacy["id"])
    assert mounts[0]["missing"] is True and primary is None
    for endpoint in ("attach-path", "ensure-registered"):
        response = client.post(f"/api/files/{endpoint}", json={"session_id": session_id, "path": str(ledger)})
        assert response.status_code == 200 and response.json()["ok"] is False
    known = files.get_registry("fixture").register("private ledger", ledger, session_id=session_id)
    assert client.get(f"/api/files/{known['id']}/download").status_code == 404
    visible = files.get_registry("fixture").register("ordinary file", normal, session_id=session_id)
    assert client.get(f"/api/files/{visible['id']}/download").content == normal.read_bytes()
