"""在途回合的会话级文件工具按最新授权收紧（tools/session_scope.py）。

场景：话题目录撤销 / PUT /api/sessions/{id}/context 在回合进行中改了会话的
挂载集。graph 会重建，但运行中的回合仍持有旧工具闭包——这些闭包必须在
**每次调用**时按最新授权收紧，而不是继续用构建时闭包里的旧挂载集。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from ginno_runtime.tools import session_scope
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.session_scope import SessionScope, record_session_auth

pytestmark = pytest.mark.unit


def _sid() -> str:
    return f"scope-test-{uuid.uuid4().hex[:10]}"


def _dir(d: Path, access: str = "rw") -> dict:
    return {"id": f"fid-{d.name}", "path": str(d), "name": d.name, "access": access, "missing": False}


def _tools(sid, workspace, dirs, primary=None):
    tools = build_builtin_tools(workspace=str(workspace), context_dirs=dirs,
                                primary_path=primary, session_id=sid)
    return {t.name: t for t in tools}


def _setup(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    ws = tmp_path / "ws"
    a = tmp_path / "mount-a"
    b = tmp_path / "mount-b"
    for d in (ws, a, b):
        d.mkdir()
        (d / "note.txt").write_text(f"{d.name}-content\n", encoding="utf-8")
    return ws, a, b, ws


def _call(tool, **kw) -> str:
    """Unified text of a tool result: NativeToolResult → display, tuple → first."""
    out = tool.func(**kw)
    if isinstance(out, tuple):
        out = out[0]
    return str(getattr(out, "display", out))


@pytest.fixture(autouse=True)
def _reset_registry():
    session_scope._VERSIONS.clear()
    session_scope._LATEST.clear()
    yield
    session_scope._VERSIONS.clear()
    session_scope._LATEST.clear()


def test_stale_read_write_edit_glob_grep_bash_refuse_revoked_mount(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    t = _tools(sid, ws, [_dir(a), _dir(b)])  # 回合开始时构建：a、b 都已授权

    # 正向对照：撤销前一切正常（真实读写）。
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert _call(t["write_file"], path=str(a / "new.txt"), content="written-a\n").startswith("wrote")
    assert (a / "note.txt").exists()
    assert "mount-a-content" in _call(t["grep_files"], pattern="mount-a-content", root=str(a))
    assert any("note.txt" in line for line in _call(t["glob_files"], pattern="*.txt", root=str(a)).splitlines())

    # 撤销 a（apply_session_context 的登记点同源）。
    assert record_session_auth(sid, [_dir(b)], None) == 1

    # 同一批旧闭包：a 上的读 / 写 / 编辑全部拒绝。
    assert _call(t["read_file"], path=str(a / "note.txt")).startswith("[error]")
    assert _call(t["write_file"], path=str(a / "new2.txt"), content="x\n").startswith("[error]")
    assert not (a / "new2.txt").exists()
    ed = t["edit_file"].func(path=str(a / "note.txt"), old="mount-a", new="EDITED")
    assert str(ed[0]).startswith("[error]") and "mount-a-content" in (a / "note.txt").read_text()
    # glob / grep：a 不再是合法搜索根。
    assert _call(t["glob_files"], pattern="*.txt", root=str(a)).startswith("[error]")
    assert _call(t["grep_files"], pattern="content", root=str(a)).startswith("[error]")
    # bash：命令里的绝对路径 token 指向 a 即拒绝。
    assert _call(t["bash"], command=f"cat {a / 'note.txt'}").startswith("[error]")

    # b 仍授权：同一批旧闭包对 b 照常可用（收紧不是全盘失效）。
    assert "mount-b-content" in _call(t["read_file"], path=str(b / "note.txt"))
    assert "mount-b-content" in _call(t["grep_files"], pattern="mount-b-content", root=str(b))
    # 工作区本身不受影响。
    (ws / "w.txt").write_text("ws-ok\n", encoding="utf-8")
    assert "ws-ok" in _call(t["read_file"], path="w.txt")


def test_revoked_primary_relative_paths_refused(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    t = _tools(sid, ws, [_dir(a), _dir(b)], primary=str(a))
    assert "mount-a-content" in _call(t["read_file"], path="note.txt")  # 相对路径以 a 为基准
    assert "note.txt" in _call(t["glob_files"], pattern="*.txt")

    record_session_auth(sid, [_dir(b)], None)

    # 主目录被撤销：相对路径解析进 a → 拒绝；默认根为 a 的 glob/grep/bash 也拒绝。
    assert _call(t["read_file"], path="note.txt").startswith("[error]")
    assert _call(t["write_file"], path="rel.txt", content="x\n").startswith("[error]")
    assert not (a / "rel.txt").exists()
    assert _call(t["glob_files"], pattern="*.txt").startswith("[error]")
    assert _call(t["grep_files"], pattern="content").startswith("[error]")
    assert _call(t["bash"], command="ls").startswith("[error]")
    # 显式指向仍授权的 b 仍可读。
    assert "mount-b-content" in _call(t["read_file"], path=str(b / "note.txt"))


def test_ro_downgrade_blocks_writes_but_keeps_reads(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    t = _tools(sid, ws, [_dir(a, "rw")])
    assert _call(t["write_file"], path=str(a / "w1.txt"), content="1\n").startswith("wrote")
    record_session_auth(sid, [_dir(a, "ro")], None)
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert _call(t["write_file"], path=str(a / "w2.txt"), content="2\n").startswith("[error]")
    assert not (a / "w2.txt").exists()
    assert str(t["edit_file"].func(path=str(a / "note.txt"), old="mount-a", new="x")[0]).startswith("[error]")


def test_grant_after_build_does_not_expand_stale_tools(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    t = _tools(sid, ws, [_dir(a)])
    record_session_auth(sid, [_dir(a), _dir(b)], None)  # 之后才授予 b
    # a 照常；b 没被这批工具绑定 → 不是合法搜索根（不扩大授权）。
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert _call(t["glob_files"], pattern="*.txt", root=str(b)).startswith("[error]")
    # 按最新授权重建的工具才带 b。
    fresh = _tools(sid, ws, [_dir(a), _dir(b)])
    assert any("note.txt" in line for line in _call(fresh["glob_files"], pattern="*.txt", root=str(b)).splitlines())
    assert "mount-b-content" in _call(fresh["read_file"], path=str(b / "note.txt"))


def test_rebuilt_tools_capture_new_version_and_noop_does_not_bump(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    _tools(sid, ws, [_dir(a)])
    assert record_session_auth(sid, [_dir(b)], None) == 1
    t = _tools(sid, ws, [_dir(b)])
    # 同一授权重复登记不升版本：新工具不因幂等对账而失效。
    assert record_session_auth(sid, [_dir(b)], None) == 1
    assert SessionScope(sid, [_dir(b)]).built_version == 1
    assert "mount-b-content" in _call(t["read_file"], path=str(b / "note.txt"))


def test_tools_without_session_are_untouched(isolated_home):
    ws, a, b, _ = _setup(isolated_home)
    t = _tools(None, ws, [_dir(a)])
    record_session_auth(_sid(), [], None)  # 别的会话的撤销
    assert SessionScope(None, [_dir(a)]).active is False
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert _call(t["write_file"], path=str(a / "w.txt"), content="x\n").startswith("wrote")
    assert any("note.txt" in line for line in _call(t["glob_files"], pattern="*.txt", root=str(a)).splitlines())


def test_bg_run_refuses_revoked_cwd(isolated_home):
    from ginno_runtime.tools.tasks import build_task_tools

    ws, a, b, _ = _setup(isolated_home)
    sid = _sid()
    bg = {t.name: t for t in build_task_tools(str(ws), context_dirs=[_dir(a), _dir(b)], session_id=sid)}
    record_session_auth(sid, [_dir(b)], None)
    assert str(bg["bg_run"].func(command="true", name="t", cwd=str(a))).startswith("[error]")
    assert str(bg["bg_run"].func(command=f"cat {a / 'note.txt'}")).startswith("[error]")


def test_existing_ro_tools_do_not_gain_write_after_upgrade(isolated_home):
    ws, a, _, _ = _setup(isolated_home)
    sid = _sid()
    old = _tools(sid, ws, [_dir(a, "ro")])
    path = a / "upgrade.txt"
    record_session_auth(sid, [_dir(a, "rw")], None)
    assert _call(old["write_file"], path=str(path), content="old").startswith("[error]")
    assert not path.exists()
    fresh = _tools(sid, ws, [_dir(a, "rw")])
    assert _call(fresh["write_file"], path=str(path), content="new").startswith("wrote")


@pytest.fixture
def outside(tmp_path: Path):
    """GINNO_HOME（= tmp_path）之外的目录——home 内的目录库条目会被强制只读。"""
    import shutil
    import uuid

    d = tmp_path.parent / f"scope-out-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _lib_dir(d: Path) -> dict:
    """真目录库条目（库在 GINNO_HOME/folders.json，目录本身在外面才是 rw）。"""
    from ginno_runtime import context_folders as cf

    fid = cf.add_folder(str(d))["id"]
    return next(x for x in cf.resolve_session_dirs([fid], None)[0] if not x.get("missing"))


def test_library_remove_and_downgrade_reach_stale_tools(tmp_path, isolated_home, outside):
    from ginno_runtime import context_folders as cf

    ws, a, b, _ = _setup(outside)
    sid = _sid()
    da, db = _lib_dir(a), _lib_dir(b)
    t = _tools(sid, ws, [da, db])
    write = lambda tool, p: _call(tool, path=str(p), content="x")  # noqa: E731
    assert write(t["write_file"], a / "ok.txt").startswith("wrote")

    cf.update_folder(da["id"], {"access": "ro"})  # 库降级：没有任何会话授权调用
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert write(t["write_file"], a / "no.txt").startswith("[error]") and not (a / "no.txt").exists()
    assert "mount-b-content" in _call(t["read_file"], path=str(b / "note.txt"))

    cf.remove_folder(db["id"])  # 库移除：旧闭包把它当已撤销根
    assert _call(t["read_file"], path=str(b / "note.txt")).startswith("[error]")
    assert _call(t["grep_files"], pattern="mount-b", root=str(b)).startswith("[error]")
    assert _call(t["bash"], command=f"cat {b / 'note.txt'}").startswith("[error]")
    # 重建的工具按库解析：db 已是 missing 标记，不在挂载集里；a 仍只读。
    rebuilt = SessionScope(sid, cf.resolve_session_dirs([da["id"], db["id"]], None)[0])
    assert [str(p) for p in rebuilt.mount_roots()] == [str(a.resolve())]
    assert [acc for _, acc in rebuilt.mounts()] == ["ro"]


def test_library_upgrade_does_not_widen_ro_tools(tmp_path, isolated_home, outside):
    from ginno_runtime import context_folders as cf

    ws, a, _, _ = _setup(outside)
    da = _lib_dir(a)
    cf.update_folder(da["id"], {"access": "ro"})
    sid = _sid()
    old = _tools(sid, ws, cf.resolve_session_dirs([da["id"]], None)[0])
    cf.update_folder(da["id"], {"access": "rw"})
    assert _call(old["write_file"], path=str(a / "old.txt"), content="x").startswith("[error]")
    assert _tools(sid, ws, cf.resolve_session_dirs([da["id"]], None)[0])["write_file"].func(
        path=str(a / "new.txt"), content="x")[0].startswith("wrote")


def test_library_changes_do_not_touch_sessionless_tools(tmp_path, isolated_home, outside):
    from ginno_runtime import context_folders as cf

    ws, a, _, _ = _setup(outside)
    da = _lib_dir(a)
    t = _tools(None, ws, cf.resolve_session_dirs([da["id"]], None)[0])
    cf.remove_folder(da["id"])
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
    assert _call(t["write_file"], path=str(a / "free.txt"), content="x").startswith("wrote")


def test_forget_session_clears_cache(isolated_home):
    from ginno_runtime.tools.session_scope import forget_session, session_auth

    ws, a, _, _ = _setup(isolated_home)
    sid = _sid()
    t = _tools(sid, ws, [_dir(a)])
    record_session_auth(sid, [], None)
    assert session_auth(sid) is not None
    forget_session(sid)
    assert session_auth(sid) is None
    # 在途旧工具：缓存清空后回到构建时授权（不扩大也不缩小）。
    assert "mount-a-content" in _call(t["read_file"], path=str(a / "note.txt"))
