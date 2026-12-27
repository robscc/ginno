"""Unit: POST /api/files/ensure-registered — attach_ref ref_id → registry entry.

老会话历史回放出的 attach_ref chip 从未注册过文件（live 转向在 ref.emit 时
才注册），点击时经此端点按路径登记（幂等、不拷贝）拿到预览所需的 file id。
相对 ref 先按会话主挂载解析，再兼容 session workspace（见
test_artifact_ref_heal 的 2026-08 事故）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.api import files as files_api
from ginno_runtime.files import get_registry, reset_registries
from ginno_runtime.server_shared import _SESSIONS

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_registry(isolated_home):
    _SESSIONS.clear()
    reset_registries()
    yield
    _SESSIONS.clear()
    reset_registries()


def _seed_session(sid: str) -> Path:
    ws = paths.session_files_dir("default", sid)
    ws.mkdir(parents=True, exist_ok=True)
    _SESSIONS[sid] = {
        "session_id": sid,
        "project_slug": "default",
        "workspace": str(ws),
    }
    return ws


async def test_registers_absolute_path_idempotently(tmp_path):
    _seed_session("s1")
    f = tmp_path / "下单链路优化机会.md"
    f.write_text("# ok", encoding="utf-8")

    r1 = await files_api.ensure_registered_endpoint(
        {"session_id": "s1", "path": str(f), "name": "下单链路优化机会.md（已补）"}
    )
    assert r1["ok"] and r1["file"]["path"] == str(f)
    assert r1["file"]["kind"] == "text"  # 按扩展名归类，SheetViewer 路由用
    assert r1["file"]["name"] == "下单链路优化机会.md（已补）"

    # 幂等：同一路径重复登记命中同一 entry，不新增
    r2 = await files_api.ensure_registered_endpoint(
        {"session_id": "s1", "path": str(f)}
    )
    assert r2["file"]["id"] == r1["file"]["id"]
    assert len(get_registry("default").list_all()) == 1


async def test_relative_ref_resolves_against_session_workspace():
    ws = _seed_session("s2")
    (ws / "report.html").write_text("<html/>", encoding="utf-8")

    r = await files_api.ensure_registered_endpoint(
        {"session_id": "s2", "path": "report.html"}
    )
    assert r["ok"]
    assert r["file"]["path"] == str((ws / "report.html").resolve())


async def test_missing_file_and_unknown_session_fail_soft():
    _seed_session("s3")
    r = await files_api.ensure_registered_endpoint(
        {"session_id": "s3", "path": "/no/such/file.md"}
    )
    assert r == {
        "ok": False, "code": "file_not_found", "error": "File not found: /no/such/file.md",
    }
    assert get_registry("default").list_all() == []

    r = await files_api.ensure_registered_endpoint(
        {"session_id": "ghost", "path": "/tmp/x.md"}
    )
    assert r == {
        "ok": False, "code": "session_not_found", "error": "session not found: ghost",
    }

@pytest.mark.parametrize("cold", [False, True])
async def test_primary_ref_and_legacy_workspace_fallback(tmp_path, monkeypatch, cold):
    from ginno_runtime import context_folders as folders

    sid = "mounted"
    ws = _seed_session(sid)
    repo = tmp_path / "repo"
    doc = repo / "docs/design/relay-question-lifecycle.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Mounted file")
    fid = folders.add_folder(str(repo), access="ro")["id"]
    meta = _SESSIONS[sid]
    meta.update(context_folders=[fid], primary_folder=fid)
    if cold:
        _SESSIONS.pop(sid)
        monkeypatch.setattr(files_api, "_resolve_session_meta", lambda _: meta)
    else:
        meta["context_dirs"], meta["primary_path"] = folders.resolve_session_dirs([fid], fid)
    name = str(doc.relative_to(repo))
    same_name = ws / name
    same_name.parent.mkdir(parents=True)
    same_name.write_text("# Unrelated workspace file")
    request = {"session_id": sid, "path": name, "name": "代答请求随原问题结束 · 实现说明"}
    first = await files_api.ensure_registered_endpoint(request)
    assert first["ok"] and first["file"]["path"] == str(doc.resolve())
    assert (await files_api.ensure_registered_endpoint(request))["file"]["id"] == first["file"]["id"]
    fallback = ws / "旧报告.md"
    fallback.write_text("# Workspace")
    old = await files_api.ensure_registered_endpoint({"session_id": sid, "path": "./旧报告.md"})
    assert old["ok"] and old["file"]["path"] == str(fallback.resolve())


async def test_unresolved_refs_never_use_process_cwd_or_escape_the_mount(tmp_path, monkeypatch):
    from ginno_runtime import context_folders as folders

    sid = "rooted"
    _seed_session(sid)
    repo = tmp_path / "repo"
    repo.mkdir()
    fid = folders.add_folder(str(repo))["id"]
    _SESSIONS[sid].update(context_folders=[fid], primary_folder=fid)
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "wrong.md"
    outside.write_text("# Wrong file")
    (repo / "redirect.md").symlink_to(outside)
    for ref in ("wrong.md", "../wrong.md", "redirect.md"):
        response = await files_api.ensure_registered_endpoint({"session_id": sid, "path": ref})
        assert response["code"] == "file_not_found"
    assert get_registry("default").list_all() == []


async def test_secondary_or_removed_folder_cannot_satisfy_relative_ref(tmp_path):
    from ginno_runtime import context_folders as folders

    sid = "scope"
    _seed_session(sid)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "report.md").write_text("# Report")
    fid = folders.add_folder(str(repo))["id"]
    meta = _SESSIONS[sid]
    meta.update(context_folders=[fid])
    request = {"session_id": sid, "path": "report.md"}
    assert (await files_api.ensure_registered_endpoint(request))["code"] == "file_not_found"
    meta.update(primary_folder=fid, remote_peer="other-machine")
    assert (await files_api.ensure_registered_endpoint(request))["code"] == "file_not_found"
    meta.pop("remote_peer")
    meta["context_dirs"], meta["primary_path"] = folders.resolve_session_dirs([fid], fid)
    folders.remove_folder(fid)
    assert (await files_api.ensure_registered_endpoint(request))["code"] == "file_not_found"
    assert get_registry("default").list_all() == []
