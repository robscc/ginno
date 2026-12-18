"""子代理继承目录的撤销边界（P07-02 目录与撤销 × P14-07 子会话与个人会话）。

父会话的目录授权被撤销 / 降级后，**继承**该目录的子代理会话（多级）必须同步收紧：
持久化 meta、内存条目、在途回合的旧工具闭包、按旧授权构建的新工具、重启恢复，
全部拿不回被撤销的目录。独立授权（子会话自己加的目录、同级会话、team-member
话题挂载）不受影响，子代也不会因父级新增目录而扩权。父级同步到子会话失败时
不得回报成功。

全部走隔离 GINNO_HOME + 合成目录，不碰真实数据。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ginno_runtime import context_folders as cf
from ginno_runtime import server_shared
from ginno_runtime.session_meta import _find_meta
from ginno_runtime.teams import topics as team_topics
from ginno_runtime.tools import build_builtin_tools
from ginno_runtime.tools import session_scope

pytestmark = pytest.mark.api


def _model(text: str = "unused"):
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    return ScriptedChatModel(scripts=[script(text=text)])


def _read_tool(sid: str, dirs=None):
    """按该会话**当前**挂载集构建 read_file（与 turn 层同源）。"""
    s = server_shared._SESSIONS.get(sid) or {}
    built = dirs if dirs is not None else list(s.get("context_dirs") or [])
    return next(t for t in build_builtin_tools(
        workspace=str(s.get("workspace") or ""), context_dirs=built,
        primary_path=s.get("primary_path") or None, session_id=sid) if t.name == "read_file")


def _read(sid: str, path: str, dirs=None) -> str:
    return str(_read_tool(sid, dirs).func(path=path))


async def _mk(parent: str | None, folders: list[str], title: str, *, type_: str = "chat") -> str:
    from ginno_runtime.api.sessions import CreateSessionRequest, create_session

    r = await create_session(CreateSessionRequest(
        project_slug="default", workspace="", title=title, type=type_,
        context_folders=folders, parent_session_id=parent))
    assert r.get("ok"), r
    return r["id"]


def _put(sid: str, folder_ids: list[str], **kw) -> dict:
    from ginno_runtime.api.sessions.relations import apply_session_context

    return apply_session_context(sid, folder_ids, None, **kw)


@pytest.fixture
def ext(tmp_path) -> Path:
    """GINNO_HOME 之外的合成目录（home 内的目录会被强制只读，干扰 rw 断言）。"""
    import shutil
    import uuid

    d = tmp_path.parent / f"ginno-inherit-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def dirs(isolated_home, patch_build_model, ext):
    patch_build_model(_model())
    ids = {}
    for name, text in (("docs", "DOCS-A\n"), ("extra", "EXTRA-B\n"), ("own", "OWN-C\n")):
        (ext / name).mkdir()
        (ext / name / "mark.txt").write_text(text, encoding="utf-8")
        ids[name] = cf.add_folder(str(ext / name))["id"]
    ids["_root"] = str(ext)
    return ids


@pytest.fixture(autouse=True)
def _reset_scope():
    session_scope._VERSIONS.clear()
    session_scope._LATEST.clear()
    yield
    session_scope._VERSIONS.clear()
    session_scope._LATEST.clear()


def _mark(home, name) -> str:
    return str(Path(home) / name / "mark.txt")


def _restart(*sids: str) -> None:
    """模拟重启：会话不再活跃，授权缓存清空，只剩落盘 meta。"""
    for sid in sids:
        server_shared._SESSIONS.pop(sid, None)
    session_scope._VERSIONS.clear()
    session_scope._LATEST.clear()


def _restore(sid: str) -> list[dict]:
    """重启后按落盘 meta 重建活跃会话（真实恢复路径 _ensure_session），返回其挂载集。"""
    from ginno_runtime.api.sessions._base import _ensure_session

    s = _ensure_session(sid)
    assert s is not None
    return list(s.get("context_dirs") or [])


def _text(out) -> str:
    if isinstance(out, tuple):
        out = out[0]
    return str(getattr(out, "display", out))


async def test_parent_revoke_tightens_child_meta_live_and_stale_tools(isolated_home, dirs):
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    secret = _mark(dirs["_root"], "docs")
    assert _find_meta(child)[0]["inherited_context_folders"] == [dirs["docs"]]
    docs = _mark(dirs["_root"], "docs")
    stale = _read_tool(child)
    stale_all = {t.name: t for t in build_builtin_tools(
        workspace=str(server_shared._SESSIONS[child]["workspace"]),
        context_dirs=list(server_shared._SESSIONS[child]["context_dirs"]), session_id=child)}
    assert "DOCS-A" in _read(child, docs)

    r = _put(parent, [])
    assert r["ok"] and r["applied"] and r["failed"] == []
    assert [(c["session_id"], c["changed"], c["ok"]) for c in r["cascade"]] == [(child, True, True)]

    # 持久化 + 内存一致；在途旧闭包拒读、拒写、glob 拒绝；重启恢复不带被撤销目录。
    assert _find_meta(child)[0]["context_folders"] == []
    assert server_shared._SESSIONS[child]["context_folders"] == []
    assert server_shared._SESSIONS[child]["context_dirs"] == []
    assert str(stale.func(path=docs)).startswith("[error]")
    assert _text(stale_all["write_file"].func(path=str(Path(dirs["_root"]) / "docs" / "n.txt"), content="x")).startswith("[error]")
    assert _text(stale_all["glob_files"].func(pattern="*.txt", root=str(Path(dirs["_root"]) / "docs"))).startswith("[error]")
    _restart(parent, child)
    assert _restore(child) == []
    assert _read(child, docs).startswith("[error]")
    _restart(parent)
    assert _put(parent, [])["ok"]


async def test_multilevel_grandchildren_follow_parent(isolated_home, dirs):
    parent = await _mk(None, [dirs["docs"], dirs["extra"]], "parent")
    child = await _mk(parent, [dirs["docs"], dirs["extra"]], "child", type_="subagent")
    grand = await _mk(child, [dirs["docs"], dirs["extra"]], "grand", type_="subagent")
    docs, extra = _mark(dirs["_root"], "docs"), _mark(dirs["_root"], "extra")
    st_child, st_grand = _read_tool(child), _read_tool(grand)
    assert "DOCS-A" in str(st_grand.func(path=docs))

    r = _put(parent, [dirs["extra"]])  # 撤销 docs、保留 extra
    assert r["ok"], r
    assert sorted(c["session_id"] for c in r["cascade"]) == sorted([child, grand]), r  # 多级摊平
    for sid in (child, grand):
        assert _find_meta(sid)[0]["context_folders"] == [dirs["extra"]]
        assert _find_meta(sid)[0]["inherited_context_folders"] == [dirs["extra"]]
    for tool in (st_child, st_grand):
        assert str(tool.func(path=docs)).startswith("[error]")
        assert "EXTRA-B" in str(tool.func(path=extra))  # 未撤销的目录照常可用

    # 中间层自己撤销也只向下收紧自己的子代，不动父级。
    r = _put(child, [])
    assert r["ok"] and [c["session_id"] for c in r["cascade"]] == [grand]
    assert _find_meta(parent)[0]["context_folders"] == [dirs["extra"]]
    assert _find_meta(grand)[0]["context_folders"] == []
    _restart(parent, child, grand)
    assert _restore(grand) == []
    assert [d["id"] for d in _restore(parent)] == [dirs["extra"]]
    # 父会话不在内存（重启后首次 PUT）：仍能按 meta 找到并级联到子代。
    _restart(parent)
    assert _put(parent, [])["ok"]
    assert _find_meta(child)[0]["context_folders"] == [] and _find_meta(grand)[0]["context_folders"] == []


async def test_independent_grants_and_siblings_untouched_no_expansion(isolated_home, dirs):
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    sibling = await _mk(None, [dirs["docs"]], "sibling")  # 同级会话：自己授权的 docs
    docs, own, extra = _mark(dirs["_root"], "docs"), _mark(dirs["_root"], "own"), _mark(dirs["_root"], "extra")

    # 子会话自己授权的目录：直接对该会话授权，新目录算它自己的。
    stale = _read_tool(child)
    r = _put(child, [dirs["docs"], dirs["own"]])
    assert r["ok"] and r["session"]["inherited_context_folders"] == [dirs["docs"]]
    assert "OWN-C" in _read(child, own)
    # 父级之后新增的目录不会流到子代（不扩权）。
    assert _put(parent, [dirs["docs"], dirs["extra"]])["ok"]
    assert _find_meta(child)[0]["context_folders"] == [dirs["docs"], dirs["own"]]
    assert [d["id"] for d in server_shared._SESSIONS[child]["context_dirs"]] == [dirs["docs"], dirs["own"]]

    r = _put(parent, [dirs["extra"]])
    assert r["ok"] and [c["session_id"] for c in r["cascade"]] == [child]
    # 子会话：继承的 docs 被撤销，自己授权的 own 保留；父级的 extra 仍然没有。
    assert _find_meta(child)[0]["context_folders"] == [dirs["own"]]
    assert str(stale.func(path=docs)).startswith("[error]")
    assert "OWN-C" in _read(child, own)
    assert [d["id"] for d in server_shared._SESSIONS[child]["context_dirs"]] == [dirs["own"]]
    # 同级会话不受影响（在途 + 重启恢复）。
    assert "DOCS-A" in _read(sibling, docs)
    _restart(sibling)
    assert [d["id"] for d in _restore(sibling)] == [dirs["docs"]]


async def test_legacy_child_without_marker_is_treated_as_inherited(isolated_home, dirs):
    """升级前建的子会话没有 inherited 标记：无法区分，按全部继承保守收紧并补写标记。"""
    import json

    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "legacy", type_="subagent")
    meta, slug = _find_meta(child)
    idx = isolated_home / "projects" / slug / "sessions" / "_index.json"
    rows = json.loads(idx.read_text())
    row = next(m for m in rows if m.get("id") == child)
    row.pop("inherited_context_folders")
    idx.write_text(json.dumps(rows, indent=2, ensure_ascii=False))
    assert "inherited_context_folders" not in _find_meta(child)[0]

    r = _put(parent, [])
    assert r["ok"] and r["cascade"] == [{"session_id": child, "changed": True, "ok": True, "error": ""}]
    assert _find_meta(child)[0]["context_folders"] == []
    assert _find_meta(child)[0]["inherited_context_folders"] == []


async def test_inherit_marker_split_at_spawn(isolated_home, dirs):
    """建子会话时与父授权重合的目录记为继承，其余算子会话自己的。"""
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"], dirs["own"]], "child", type_="subagent")
    meta = _find_meta(child)[0]
    assert meta["inherited_context_folders"] == [dirs["docs"]]
    assert _put(parent, [])["ok"]
    assert _find_meta(child)[0]["context_folders"] == [dirs["own"]]


async def test_team_member_child_is_not_cascade_governed(isolated_home, dirs):
    """team-member 带 parent 链但目录由话题挂载治理：父级撤销不级联到它。"""
    parent = await _mk(None, [dirs["docs"]], "main")
    member = await _mk(parent, [dirs["docs"]], "member", type_="team-member")
    r = _put(parent, [])
    assert r["ok"] and r["cascade"] == []
    assert _find_meta(member)[0]["context_folders"] == [dirs["docs"]]
    assert "DOCS-A" in _read(member, _mark(dirs["_root"], "docs"))


async def test_library_remove_and_downgrade_revoke_cached_auth(isolated_home, dirs, ext, client):
    parent = await _mk(None, [dirs["docs"], dirs["extra"]], "parent")
    child = await _mk(parent, [dirs["docs"], dirs["extra"]], "child", type_="subagent")
    docs, extra = _mark(dirs["_root"], "docs"), _mark(dirs["_root"], "extra")
    tools = {sid: _read_tool(sid) for sid in (parent, child)}
    write = {sid: next(t for t in build_builtin_tools(
        workspace=str(server_shared._SESSIONS[sid]["workspace"]),
        context_dirs=list(server_shared._SESSIONS[sid]["context_dirs"]),
        session_id=sid) if t.name == "write_file") for sid in (parent, child)}
    assert _text(write[parent].func(path=str(ext / "extra" / "ok.txt"), content="x")).startswith("wrote")
    for sid in (parent, child):
        assert "DOCS-A" in _text(tools[sid].func(path=docs))
        assert "EXTRA-B" in _text(tools[sid].func(path=extra))

    # 库降级 extra → ro：两会话的旧工具立即拒写、仍可读。
    assert client.patch(f"/api/folders/{dirs['extra']}", json={"access": "ro"}).json()["ok"]
    for sid in (parent, child):
        assert "EXTRA-B" in _text(tools[sid].func(path=extra))
        assert _text(write[sid].func(path=str(ext / "extra" / "w.txt"), content="x")).startswith("[error]")
        assert not (ext / "extra" / "w.txt").exists()
    # 库移除 docs：没有任何会话授权变更调用，旧闭包与新工具都读不到。
    assert client.delete(f"/api/folders/{dirs['docs']}").json()["removed"] is True
    for sid in (parent, child):
        assert _text(tools[sid].func(path=docs)).startswith("[error]")
        assert "EXTRA-B" in _text(tools[sid].func(path=extra))
    # 库里已没有 docs：重建的会话拿不到它（missing 标记），extra 按 ro 恢复。
    _restart(parent, child)
    assert [d["id"] for d in _restore(child) if not d.get("missing")] == [dirs["extra"]]
    assert [d.get("access") for d in _restore(parent) if not d.get("missing")] == ["ro"]
    # 目录库移除的拒绝同样持久：重启后新建的工具读不到已移除的 docs。
    assert _read(child, docs).startswith("[error]") and _read(parent, docs).startswith("[error]")


async def test_cascade_failure_is_not_reported_as_success(isolated_home, dirs, monkeypatch):
    from ginno_runtime.api.sessions import relations

    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    grand = await _mk(child, [dirs["docs"]], "grand", type_="subagent")
    real = relations.apply_session_context

    def flaky(sid, folder_ids, primary_id, **kw):
        if sid == grand:
            return {"ok": False, "error": "unknown session"}
        return real(sid, folder_ids, primary_id, **kw)

    monkeypatch.setattr(relations, "apply_session_context", flaky)
    r = _put(parent, [])
    assert r["ok"] is False and r["applied"] is True and r["error"] == "descendant_sync_failed"
    assert [(c["session_id"], c["ok"], c["error"]) for c in r["failed"]] == [(grand, False, "unknown session")]
    assert _find_meta(parent)[0]["context_folders"] == []      # 本会话已生效
    assert _find_meta(child)[0]["context_folders"] == []       # 成功的子会话已收紧
    assert _find_meta(grand)[0]["context_folders"] == [dirs["docs"]]  # 失败的如实暴露
    monkeypatch.setattr(relations, "apply_session_context", real)
    # 重试同一操作幂等补齐。
    assert _put(parent, [])["ok"]
    assert _find_meta(grand)[0]["context_folders"] == []


async def test_topic_member_sync_failure_surfaces(client, isolated_home, dirs, monkeypatch):
    from ginno_runtime.api import teams as teams_api
    from ginno_runtime.api.sessions import CreateSessionRequest, create_session
    from ginno_runtime.teams import store as team_store

    main = await create_session(CreateSessionRequest(project_slug="default", workspace="", title="👥 群", type="team"))
    await teams_api.create_team_endpoint(teams_api.CreateTeamRequest(
        name="群", project_slug="default", main_session_id=main["id"], mode="mention",
        workspace=str(isolated_home / "ws"), context_folders=[dirs["docs"]], primary_folder=dirs["docs"]))
    tid = team_store.list_teams()[0]["id"]
    a = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="dev", display_name="开发")))["member"]
    q = (await teams_api.create_topic_endpoint(tid, teams_api.TopicCreateRequest(title="Q1")))["topic"]
    sid = await team_topics.ensure_topic_member_session(team_store.get_team(tid), q["topic_id"], a["instance_id"])
    r = await teams_api.patch_topic_endpoint(tid, q["topic_id"], {"mounts": [{"folder": dirs["docs"], "instance_ids": [a["instance_id"]]}]})
    assert r["ok"] and sid in r["synced_sessions"], r
    assert _find_meta(sid)[0]["context_folders"] == [dirs["docs"]]

    real = team_topics.sync_topic_member_context_report
    monkeypatch.setattr(team_topics, "sync_topic_member_context_report",
                        lambda team, tp: ([], {sid: "descendant_sync_failed"}))
    r = await teams_api.patch_topic_endpoint(tid, q["topic_id"], {"mounts": []})
    body = r.body if hasattr(r, "body") else None
    assert r.status_code == 500 and b"SESSION_SYNC_FAILED" in body
    assert team_store.get_topic(team_store.get_team(tid), q["topic_id"])["mounts"] == []  # 挂载本身已落盘
    monkeypatch.setattr(team_topics, "sync_topic_member_context_report", real)
    assert (await teams_api.patch_topic_endpoint(tid, q["topic_id"], {"mounts": []}))["ok"]
    # 话题撤销持久：重启恢复后成员会话挂载为空，新建工具仍拒绝真实文件；
    # 话题重新挂载（明确授予）后放行。
    docs = _mark(dirs["_root"], "docs")
    _restart(sid)
    assert _restore(sid) == []
    assert _read(sid, docs).startswith("[error]")
    r = await teams_api.patch_topic_endpoint(
        tid, q["topic_id"], {"mounts": [{"folder": dirs["docs"], "instance_ids": [a["instance_id"]]}]})
    assert r["ok"], r
    assert "DOCS-A" in _read(sid, docs)


async def test_session_delete_clears_auth_cache(isolated_home, dirs, client):
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    _put(parent, [dirs["docs"]])
    assert parent in session_scope._LATEST
    r = client.delete(f"/api/sessions/{parent}").json()
    assert r.get("ok"), r
    assert parent not in session_scope._VERSIONS and parent not in session_scope._LATEST
    assert child not in session_scope._LATEST
    assert _find_meta(child) is None and _find_meta(parent) is None


def test_side_question_tools_bound_to_session_scope(isolated_home, dirs):
    from ginno_runtime.api.stream.side_question import build_read_tools

    sid = "btw-scope"
    d, _ = cf.resolve_session_dirs([dirs["docs"]], None)
    session = {"workspace": str(isolated_home / "ws"), "context_dirs": d, "session_id": sid}
    secret = _mark(dirs["_root"], "docs")
    bound = next(t for t in build_read_tools(session) if t.name == "read_file")
    assert "DOCS-A" in str(bound.func(path=secret))
    session_scope.record_session_auth(sid, [], None)
    assert str(bound.func(path=secret)).startswith("[error]")

    # 无 session_id 的调用方（未绑定会话）行为不变。
    free = next(t for t in build_read_tools({"workspace": str(isolated_home / "ws"), "context_dirs": d}) if t.name == "read_file")
    assert "DOCS-A" in str(free.func(path=secret))


async def test_umount_command_reports_unsynced_child(isolated_home, dirs, monkeypatch):
    from ginno_runtime.api.sessions import relations
    from ginno_runtime.commands.mount_cmds import _umount_handler

    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    real = relations.apply_session_context
    monkeypatch.setattr(relations, "apply_session_context",
                        lambda sid, f, p, **k: {"ok": False, "error": "boom"} if sid == child else real(sid, f, p, **k))
    out = _umount_handler(session=server_shared._SESSIONS[parent], args="docs")
    assert "Unmounted" not in out and "subagent session" in out and child[:8] in out
    # 本会话确实已卸载；子会话如实仍持有旧目录（重试后补齐）。
    assert _find_meta(parent)[0]["context_folders"] == []
    assert _find_meta(child)[0]["context_folders"] == [dirs["docs"]]
    monkeypatch.setattr(relations, "apply_session_context", real)
    _put(parent, [])
    assert _find_meta(child)[0]["context_folders"] == []


async def test_child_own_missing_folder_does_not_break_cascade(isolated_home, dirs, client):
    """子会话自己授权的目录后来从目录库移除：父级变更仍能级联，不报假失败。"""
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"], dirs["own"]], "child", type_="subagent")
    assert client.delete(f"/api/folders/{dirs['own']}").json()["removed"] is True
    r = _put(parent, [])
    assert r["ok"] and r["failed"] == [], r
    assert _find_meta(child)[0]["context_folders"] == []


# ---- 持久撤销（授权缓存是进程内存：重启后按空挂载集新建的工具不得重新读到） --------


def _write_tool(sid: str):
    s = server_shared._SESSIONS.get(sid) or {}
    return next(t for t in build_builtin_tools(
        workspace=str(s.get("workspace") or ""), context_dirs=list(s.get("context_dirs") or []),
        session_id=sid) if t.name == "write_file")


async def test_explicit_revoke_persists_across_restart_until_regranted(isolated_home, dirs):
    """撤销按会话持久记录：重启后新建的工具读/写/glob 全拒；重新明确授予后新工具放行，
    撤销前构建的旧工具不因此扩权；以只读重新授予则只放行读。"""
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    docs_dir = Path(dirs["_root"]) / "docs"
    docs = _mark(dirs["_root"], "docs")
    stale_rw = _write_tool(child)
    assert _text(stale_rw.func(path=str(docs_dir / "a.txt"), content="a")).startswith("wrote")

    assert _put(parent, [])["ok"]
    for sid in (parent, child):
        assert _find_meta(sid)[0]["revoked_context_folders"] == [str(docs_dir.resolve())]

    # 模拟主审场景：恢复后子会话挂载集为空，但真实文件仍在。
    _restart(parent, child)
    assert _restore(child) == [] and _restore(parent) == []
    for sid in (parent, child):
        assert _read(sid, docs).startswith("[error]"), sid
        assert _text(_write_tool(sid).func(path=str(docs_dir / "n.txt"), content="x")).startswith("[error]")
        g = next(t for t in build_builtin_tools(workspace="", session_id=sid) if t.name == "glob_files")
        assert _text(g.func(pattern="*.txt", root=str(docs_dir))).startswith("[error]")
    assert not (docs_dir / "n.txt").exists()
    # 相对路径落进已撤销目录同样拒绝。
    server_shared._SESSIONS[child]["workspace"] = str(docs_dir)
    try:
        assert _read(child, "mark.txt").startswith("[error]")
    finally:
        server_shared._SESSIONS[child]["workspace"] = ""
    # 经符号链接访问也拒绝（按真实路径比对）。
    link = Path(dirs["_root"]) / "link-docs"
    link.symlink_to(docs_dir)
    assert _read(child, str(link / "mark.txt")).startswith("[error]")

    # 重新明确授予父会话（只读）：父的新工具可读、不可写；撤销前构建的旧 rw 工具
    # 仍被拒（不扩权）。父级重新授予不下流到子代理（与「父级新增目录不下流」一致），
    # 子代理要对它自己明确授予才放行。
    assert cf.update_folder(dirs["docs"], {"access": "ro"})["access"] == "ro"
    assert _put(parent, [dirs["docs"]])["ok"]
    assert _find_meta(parent)[0]["revoked_context_folders"] == []
    assert "DOCS-A" in _read(parent, docs)
    assert _text(_write_tool(parent).func(path=str(docs_dir / "w.txt"), content="x")).startswith("[error]")
    assert _text(stale_rw.func(path=str(docs_dir / "w.txt"), content="x")).startswith("[error]")
    assert _read(child, docs).startswith("[error]")
    assert _put(child, [dirs["docs"]])["ok"]
    assert _find_meta(child)[0]["revoked_context_folders"] == []
    assert "DOCS-A" in _read(child, docs)
    assert _text(_write_tool(child).func(path=str(docs_dir / "w.txt"), content="x")).startswith("[error]")
    assert _text(_write_tool(child).func(path=str(docs_dir / "w.txt"), content="x")).startswith("[error]")
    _restart(parent, child)
    _restore(child)
    assert "DOCS-A" in _read(child, docs) and "DOCS-A" in _read(parent, docs)
    assert not (docs_dir / "w.txt").exists()


async def test_nested_revoke_is_most_specific(isolated_home, dirs, ext):
    """被撤销的子目录在仍挂载的父目录之下 → 继续拒绝；重新授予的子目录在已撤销的
    父目录之下 → 放行，父目录其余部分仍拒绝。"""
    (ext / "nest" / "inner").mkdir(parents=True)
    (ext / "nest" / "outer.txt").write_text("OUTER\n", encoding="utf-8")
    (ext / "nest" / "inner" / "in.txt").write_text("INNER\n", encoding="utf-8")
    nest = cf.add_folder(str(ext / "nest"))["id"]
    inner = cf.add_folder(str(ext / "nest" / "inner"))["id"]
    sid = await _mk(None, [nest, inner], "nest")
    outer, inside = str(ext / "nest" / "outer.txt"), str(ext / "nest" / "inner" / "in.txt")
    assert "INNER" in _read(sid, inside) and "OUTER" in _read(sid, outer)

    assert _put(sid, [nest])["ok"]  # 撤销 inner，父 nest 仍在
    assert _read(sid, inside).startswith("[error]")
    assert "OUTER" in _read(sid, outer)

    assert _put(sid, [inner])["ok"]  # 撤销 nest，重新明确授予 inner
    assert "INNER" in _read(sid, inside)
    assert _read(sid, outer).startswith("[error]")
    _restart(sid)
    assert [d["id"] for d in _restore(sid)] == [inner]
    assert "INNER" in _read(sid, inside) and _read(sid, outer).startswith("[error]")


async def test_persisted_revoke_is_per_session_not_global(isolated_home, dirs):
    """撤销只约束该会话及其子代理：从未授权过该目录的独立会话不受新增限制。"""
    parent = await _mk(None, [dirs["docs"]], "parent")
    assert _put(parent, [])["ok"]
    docs = _mark(dirs["_root"], "docs")
    # 父级撤销后新建的子代理：撤销根随继承带下来，不会因新建而复活。
    late = await _mk(parent, [], "late", type_="subagent")
    _restart(parent, late)
    assert _restore(late) == []
    assert _read(late, docs).startswith("[error]")
    # 无关的独立会话：没有被写入任何撤销记录，行为与从前一致（通用读不受限）。
    other = await _mk(None, [dirs["extra"]], "other")
    assert _find_meta(other)[0].get("revoked_context_folders") is None
    _restart(other)
    _restore(other)
    assert "DOCS-A" in _read(other, docs)


async def test_session_delete_does_not_resurrect_revoked_dir(isolated_home, dirs, client):
    """forget_session 清掉版本缓存后，撤销后构建的工具仍拒绝（撤销根在构建时定格）。"""
    parent = await _mk(None, [dirs["docs"]], "parent")
    assert _put(parent, [])["ok"]
    docs = _mark(dirs["_root"], "docs")
    tool, wtool = _read_tool(parent), _write_tool(parent)  # 删除前构建
    assert session_scope._LATEST[parent][0] == 1
    assert client.delete(f"/api/sessions/{parent}").json()["ok"]
    assert parent not in session_scope._LATEST
    assert _find_meta(parent) is None
    assert str(tool.func(path=docs)).startswith("[error]")
    assert _text(wtool.func(path=str(Path(dirs["_root"]) / "docs" / "z.txt"), content="z")).startswith("[error]")


async def test_library_removal_persists_for_referencing_sessions_only(isolated_home, dirs, client):
    parent = await _mk(None, [dirs["docs"]], "parent")
    child = await _mk(parent, [dirs["docs"]], "child", type_="subagent")
    other = await _mk(None, [dirs["extra"]], "other")
    docs = _mark(dirs["_root"], "docs")
    assert client.delete(f"/api/folders/{dirs['docs']}").json()["removed"] is True
    docs_real = str((Path(dirs["_root"]) / "docs").resolve())
    for sid in (parent, child):
        assert _find_meta(sid)[0]["revoked_context_folders"] == [docs_real]
    assert "revoked_context_folders" not in _find_meta(other)[0]
    _restart(parent, child, other)
    _restore(child), _restore(parent), _restore(other)
    for sid in (parent, child):
        assert _read(sid, docs).startswith("[error]"), sid
    assert "DOCS-A" in _read(other, docs)  # 从未引用过 docs 的会话不受影响
    # 目录库重新加入同一路径并明确授予 → 放行。
    fid = cf.add_folder(str(Path(dirs["_root"]) / "docs"))["id"]
    assert _put(parent, [fid])["ok"]
    assert _find_meta(parent)[0]["revoked_context_folders"] == []
    assert "DOCS-A" in _read(parent, docs)
    assert _read(child, docs).startswith("[error]")  # 子代理需自己明确授予
    assert _put(child, [fid])["ok"]
    assert "DOCS-A" in _read(child, docs)
