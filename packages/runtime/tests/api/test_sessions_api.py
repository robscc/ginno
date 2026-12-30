"""API integration tests for the /sessions endpoints."""

from __future__ import annotations

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths, server
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api


def _post_session(client, **overrides):
    body = {"project_slug": "default", "workspace": "/tmp/gw", "agent_id": "dev"}
    body.update(overrides)
    return client.post("/api/sessions", json=body)


def test_create_session_returns_meta_and_persists(client, patch_build_model):
    patch_build_model(script(text="ok"))
    r = _post_session(client)
    data = r.json()
    assert r.status_code == 200
    assert data["ok"] is True
    assert data["id"]
    assert data["agent_id"] == "dev"
    assert data["provider"] == "custom"  # nothing enabled -> fallthrough
    # persisted to the on-disk session index
    index = json.loads(paths.session_index_path("default").read_text())
    assert any(m["id"] == data["id"] for m in index)


def test_create_session_default_title_follows_agent(client, patch_build_model):
    patch_build_model(script(text="ok"))
    data = _post_session(client, agent_id="research").json()
    assert data["title"] == "Research Agent session"
    assert data["title_auto"] is True


def test_create_session_explicit_title(client, patch_build_model):
    patch_build_model(script(text="ok"))
    data = _post_session(client, title="My Chat").json()
    assert data["title"] == "My Chat"
    assert data["title_auto"] is False


def test_create_session_binds_workflow_id(client, patch_build_model):
    patch_build_model(script(text="ok"))
    data = _post_session(client, agent_id="workflow-dev", workflow_id="wf-abc").json()
    assert data["ok"] is True
    assert data["workflow_id"] == "wf-abc"
    assert data["agent_id"] == "workflow-dev"
    index = json.loads(paths.session_index_path("default").read_text())
    hit = next(m for m in index if m["id"] == data["id"])
    assert hit["workflow_id"] == "wf-abc"
    # in-memory session carries the bind (used by turn-context injection)
    from ginno_runtime.server_shared import _SESSIONS

    assert _SESSIONS[data["id"]]["workflow_id"] == "wf-abc"


def test_ensure_session_restores_workflow_id_after_restart(client, patch_build_model):
    """Sidecar restart drops _SESSIONS; the bind must come back from disk meta."""
    patch_build_model(script(text="ok"))
    data = _post_session(client, agent_id="workflow-dev", workflow_id="wf-abc").json()
    sid = data["id"]
    from ginno_runtime.api.sessions import _ensure_session
    from ginno_runtime.server_shared import _SESSIONS

    _SESSIONS.pop(sid, None)
    rebuilt = _ensure_session(sid)
    assert rebuilt is not None
    assert rebuilt["workflow_id"] == "wf-abc"
    assert rebuilt["agent_id"] == "workflow-dev"
    assert _SESSIONS[sid]["workflow_id"] == "wf-abc"


def test_create_session_model_error_returns_ok_false(client, monkeypatch):
    def boom(*a, **k):
        raise ValueError("provider disabled")

    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", boom)
    data = _post_session(client).json()
    assert data["ok"] is False
    assert "provider disabled" in data["error"]


def test_list_sessions_prefers_disk_index(client, patch_build_model):
    """有磁盘索引时列表以磁盘为准：内存里的标题被改写也不会盖过去。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    disk = [m for m in json.loads(paths.session_index_path("default").read_text()) if m["id"] == sid]
    assert disk, "创建会话后磁盘索引里应有它"
    disk[0]["title"] = "disk-title"
    paths.session_index_path("default").write_text(json.dumps(disk + [m for m in json.loads(paths.session_index_path("default").read_text()) if m["id"] != sid]))
    server._SESSIONS[sid]["title"] = "memory-only-title"
    rows = client.get("/api/sessions?project_slug=default").json()
    assert [(s["id"], s["title"]) for s in rows if s["id"] == sid] == [(sid, "disk-title")], rows


def test_sidebar_index_version_is_project_scoped_and_empty_index_wins(client, patch_build_model):
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    path = "/api/sessions?project_slug=default"
    initial = client.get(path).headers["X-Session-Index"]
    head = client.head(path, headers={"Origin": "http://127.0.0.1:3000"})
    # Split-origin dev builds need to read both recovery validators.
    exposed = head.headers["access-control-expose-headers"].lower()
    assert "x-session-index" in exposed and "x-ginno-checkpoint" in exposed
    assert head.status_code == 200 and head.content == b""
    assert head.headers["X-Session-Index"] == initial
    assert client.head("/api/sessions?project_slug=other").headers["X-Session-Index"] == "absent"
    assert client.head("/api/sessions?project_slug=../other").status_code == 400
    paths.session_index_path("default").write_text("[]")
    assert sid in server._SESSIONS
    assert client.head(path).headers["X-Session-Index"] != initial
    assert client.get(path).json() == []


def test_get_session(client, patch_build_model):
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    got = client.get(f"/api/sessions/{sid}").json()
    # in-memory session shape keys the id as `session_id`
    assert got["session_id"] == sid


def test_patch_agent_switch_rejected_and_title_untouched(client, patch_build_model):
    """P03-02：个人会话身份锁定——换绑 409 SESSION_AGENT_LOCKED，整次变更不落盘。"""
    patch_build_model(script(text="ok"))
    data = _post_session(client, agent_id="dev").json()
    r = client.patch(f"/api/sessions/{data['id']}", json={"agent_id": "research", "title": "X"})
    assert r.status_code == 409
    assert r.json()["code"] == "SESSION_AGENT_LOCKED"
    got = client.get(f"/api/sessions/{data['id']}").json()
    assert got["agent_id"] == "dev" and got["title"] == data["title"]
    assert got["title_auto"] is True


def test_patch_explicit_title_stops_auto_follow(client, patch_build_model):
    patch_build_model(script(text="ok"))
    sid = _post_session(client, agent_id="dev").json()["id"]
    client.patch(f"/api/sessions/{sid}", json={"title": "Pinned"})
    # echoing the bound agent back (old clients resend the whole record) is a
    # no-op on identity and must NOT rename a manually-pinned title
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "dev"}).json()
    assert r["session"]["title"] == "Pinned"
    assert r["session"]["title_auto"] is False
    assert r["session"]["agent_id"] == "dev"


def test_patch_model_switch_updates_meta_and_keeps_entry(client, patch_build_model):
    """模型热切语义变更（model-assignment-design.md §3.2）：非结构切换原地更新
    内存条目——graph 经 make_session_model_getter 逐调用解析模型，运行中的
    turn 下一个 superstep 生效，不再 pop + 断线重连重建。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    from ginno_runtime.server_shared import _SESSIONS

    assert sid in _SESSIONS
    r = client.patch(f"/api/sessions/{sid}", json={"model": "other-model"}).json()
    assert r["ok"] is True
    assert r["session"]["model"] == "other-model"
    # 条目仍在（graph 不重建）；绑定字段原地换新
    assert sid in _SESSIONS
    assert _SESSIONS[sid]["model_name"] == "other-model"


def test_patch_model_switch_rejects_invalid(client, monkeypatch):
    def fake(provider, model=None, session_id=None, thinking_effort=None):
        if model == "nope":
            raise ValueError("unknown model")
        return object()

    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", fake)
    sid = _post_session(client).json()["id"]
    r = client.patch(f"/api/sessions/{sid}", json={"model": "nope"}).json()
    assert r["ok"] is False
    assert "unknown model" in r["error"]


def test_touch_session_title_first_message_then_bump(monkeypatch):
    import asyncio

    from ginno_runtime.api import stream as stream_mod

    calls: dict = {}
    monkeypatch.setattr(
        stream_mod, "_find_meta", lambda sid: ({"id": sid, "title_auto": True}, "default")
    )

    def fake_patch(slug, sid, patch):
        calls["patch"] = patch
        return {"id": sid, **patch}

    monkeypatch.setattr(stream_mod, "_session_meta_patch", fake_patch)
    events: list = []

    async def fake_push(sid, kind, payload, turn_id):
        events.append((kind, payload))

    monkeypatch.setattr(stream_mod, "_push_session_event", fake_push)

    session: dict = {}
    asyncio.run(stream_mod._touch_session_title("default", "s1", session, "hello\nworld", "t1"))
    # truncated placeholder + LLM subject title armed for title_gen
    assert calls["patch"] == {
        "title": "hello world",
        "title_auto": False,
        "title_llm_pending": True,
        "title_seed": "hello\nworld",
    }
    assert events == [("session_title", {"title": "hello world"})]
    assert session["title_auto"] is False

    # Both formats can be present when a session changes UI language.
    page = '{"server":"launchboard","tool":"mcp_launchboard_show_board","instance":"release-demo"}'
    for prefix in ("当前 MCP 页面引用（仅数据）", "Current MCP view reference (data only)"):
        text = f"查发布进度\n\n{prefix} {page}"
        asyncio.run(stream_mod._touch_session_title("default", "s1", session, text, "t-app"))
        assert calls["patch"]["title"] == calls["patch"]["title_seed"] == "查发布进度"
        assert events[-1] == ("session_title", {"title": "查发布进度"})

    xml = ('<ginno_mcp_page v="1" usage="data-only" server="A&amp;B" tool="mcp_launchboard_show_board" '
           'instance="release-demo" view="LB-28" title="发布 &amp; 审核 &lt;A&gt; &quot;B&quot; &apos;C&apos;"/>')
    for text, expected in [
        (f"查发布进度\n\n{xml}", "查发布进度"),
        (xml, "发布 & 审核 <A> \"B\" 'C'"),
        (f"解释一下 {xml}", f"解释一下 {xml}"),
        (xml.replace('v="1"', 'v="2"'), xml.replace('v="1"', 'v="2"')),
        (xml.replace('&amp;', '&custom;'), xml.replace('&amp;', '&custom;')),
    ]:
        asyncio.run(stream_mod._touch_session_title("default", "s1", session, text, "t-xml"))
        assert calls["patch"]["title_seed"] == expected
        assert calls["patch"]["title"] == expected[:40]

    # subsequent turn: title sticks, only the `updated` bump (empty patch)
    monkeypatch.setattr(
        stream_mod, "_find_meta", lambda sid: ({"id": sid, "title_auto": False}, "default")
    )
    calls.clear()
    events.clear()
    asyncio.run(stream_mod._touch_session_title("default", "s1", session, "again", "t2"))
    assert calls["patch"] == {}
    assert events == []


def test_patch_title_clears_llm_pending(client, patch_build_model):
    from ginno_runtime.session_meta import _session_meta_patch

    patch_build_model(script(text="ok"))
    sid = _post_session(client, agent_id="dev").json()["id"]
    # arm as if the first turn had started (title_gen pending)
    _session_meta_patch("default", sid, {"title_llm_pending": True, "title_seed": "x"})
    r = client.patch(f"/api/sessions/{sid}", json={"title": "Pinned"}).json()
    assert r["session"]["title"] == "Pinned"
    # a manual rename cancels the pending LLM title
    index = {m["id"]: m for m in json.loads(paths.session_index_path("default").read_text())}
    assert index[sid]["title_llm_pending"] is False


def test_delete_session_removes_index_and_checkpoint(client, patch_build_model):
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    other = _post_session(client).json()["id"]
    before_count = len(client.get("/api/sessions").json())
    assert any(m["id"] == sid for m in json.loads(paths.session_index_path("default").read_text()))
    # a checkpoint file exists once the session has run at least once; create it
    cp = paths.project_sessions_dir("default") / f"{sid}.json"
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text('{"checkpoints": []}')
    assert cp.exists()

    r = client.delete(f"/api/sessions/{sid}")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    # gone from the index — and nothing else was: the other sessions stay
    index = json.loads(paths.session_index_path("default").read_text())
    assert [m["id"] for m in index if m["id"] == sid] == []
    assert len(index) == before_count - 1
    # checkpoint file removed (log + legacy forms)
    assert not cp.exists()
    assert not cp.with_suffix(".jsonl").exists()
    # no longer listed
    listed = client.get("/api/sessions").json()
    assert [s["id"] for s in listed if s["id"] == sid] == []
    assert len(listed) == before_count - 1


def test_delete_session_unknown_is_ok(client):
    r = client.delete("/api/sessions/does-not-exist")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_rename_session_updates_title(client, patch_build_model):
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    r = client.patch(f"/api/sessions/{sid}", json={"title": "My Renamed Session"}).json()
    assert r["session"]["title"] == "My Renamed Session"
    assert r["session"]["title_auto"] is False
    # persisted + reflected in the list
    listed = {s["id"]: s for s in client.get("/api/sessions").json()}
    assert listed[sid]["title"] == "My Renamed Session"


def test_create_session_quick_type_persists(client, patch_build_model):
    """type="quick" flows through response, on-disk index, and _SESSIONS."""
    patch_build_model(script(text="ok"))
    data = _post_session(client, type="quick").json()
    assert data["ok"] is True
    assert data["type"] == "quick"
    index = json.loads(paths.session_index_path("default").read_text())
    hit = next(m for m in index if m["id"] == data["id"])
    assert hit["type"] == "quick"
    from ginno_runtime.server_shared import _SESSIONS

    assert _SESSIONS[data["id"]]["type"] == "quick"


def test_create_session_regular_defaults_main_type(client, patch_build_model):
    """常规会话的 type 常驻为 "main"（2026-10-29 worker-bus 起的有意契约：
    type 是订阅/筛选的稳定字段，session_meta 对旧索引也会回填 main）。"""
    patch_build_model(script(text="ok"))
    data = _post_session(client).json()
    assert data["type"] == "main"
    index = json.loads(paths.session_index_path("default").read_text())
    hit = next(m for m in index if m["id"] == data["id"])
    assert hit["type"] == "main"


def test_pin_session_persists_and_unpins(client, patch_build_model):
    """侧栏置顶：pinned 落盘到索引，False 也能存（_session_meta_patch 只过滤 None）。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]

    def disk():
        return {m["id"]: m for m in json.loads(paths.session_index_path("default").read_text())}

    r = client.patch(f"/api/sessions/{sid}", json={"pinned": True}).json()
    assert r["ok"] is True and r["session"]["pinned"] is True
    assert disk()[sid]["pinned"] is True
    assert next(s for s in client.get("/api/sessions").json() if s["id"] == sid)["pinned"] is True

    # 取消置顶必须落盘（不能和 None 一样被吃掉）
    r = client.patch(f"/api/sessions/{sid}", json={"pinned": False}).json()
    assert r["session"]["pinned"] is False
    assert disk()[sid]["pinned"] is False


def test_session_icon_follows_agent_icon_empty_falls_back(client, patch_build_model):
    """会话行图标 = agent.icon；agent 未配置 icon（空串）时留空，
    由前端渲染品牌鸭兜底（icons.tsx AgentIcon）。"""
    patch_build_model(script(text="ok"))

    # 已配置 icon 的 agent：会话继承该图标
    data = _post_session(client, agent_id="dev").json()
    assert data["icon"] == "terminal"
    assert data["agent_id"] == "dev"

    # 该 agent 未配置 icon：不再落 "message-square" 占位，而是空串
    from ginno_runtime.agents import registry

    registry.update_agent("dev", {"icon": ""})
    blank = _post_session(client, agent_id="dev", title="blank").json()
    assert blank["icon"] == ""


# ------- 模型热切 PATCH（model-assignment-design.md §3.2）-------
def test_patch_model_switch_is_inplace(client, patch_build_model, monkeypatch):
    """model-only 切换 = 原地更新：条目不弹、graph 不重建、无需断线重连。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    from ginno_runtime import server_shared
    from ginno_runtime.server_shared import _SESSIONS

    entry = _SESSIONS[sid]
    fresh = object()  # 与创建实例不同的新模型对象
    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", lambda *a, **k: fresh)
    pushed: list = []

    async def fake_push(session_id, event, data, turn_id=None):
        pushed.append((session_id, event, data))

    monkeypatch.setattr(server_shared, "_push_session_event", fake_push)

    data = client.patch(f"/api/sessions/{sid}", json={"provider": "custom", "model": "glm-4.7"}).json()
    assert data["ok"] is True
    assert _SESSIONS[sid] is entry  # 同一条目：运行中的 turn 不受打断
    assert entry["model"] is fresh
    assert entry["model_provider"] == "custom"
    assert entry["model_name"] == "glm-4.7"
    # meta 落盘（重启后 _ensure_session 用它重建）
    index = json.loads(paths.session_index_path("default").read_text())
    hit = next(m for m in index if m["id"] == sid)
    assert hit["model"] == "glm-4.7"
    # WS 事件：下一个 superstep 生效语义
    assert pushed and pushed[0][1] == "session.model_changed"
    assert pushed[0][2]["model"] == "glm-4.7"
    assert pushed[0][2]["effective"] == "next_step"


def test_patch_model_with_bound_agent_echo_is_not_structural(client, patch_build_model, monkeypatch):
    """P03-02：个人会话不能换绑后，「模型切换 + 回传原 agent_id」不再是结构
    变更——模型热切原地更新，条目保留。换绑本身见 test_session_agent_identity。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    from ginno_runtime.server_shared import _SESSIONS

    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", lambda *a, **k: object())
    data = client.patch(
        f"/api/sessions/{sid}",
        json={"provider": "custom", "model": "glm-4.7", "agent_id": "dev"},
    ).json()
    assert data["ok"] is True
    assert sid in _SESSIONS
    assert data["session"]["agent_id"] == "dev"


def test_patch_model_build_failure_returns_ok_false(client, patch_build_model, monkeypatch):
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]

    def boom(*a, **k):
        raise ValueError("no such model")

    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", boom)
    data = client.patch(f"/api/sessions/{sid}", json={"model": "broken"}).json()
    assert data["ok"] is False and "no such model" in data["error"]


def test_make_session_model_getter_follows_and_memos(isolated_home):
    from ginno_runtime.server_shared import _SESSIONS, make_session_model_getter

    m1, m2 = object(), object()
    get = make_session_model_getter("s1", m1)
    assert get() is m1  # 无条目 → 初值兜底
    _SESSIONS["s1"] = {"model": m2}
    assert get() is m2  # 跟随原地热切
    _SESSIONS.pop("s1", None)
    assert get() is m2  # 清表窗口回落 memo，绝不返回 None


# ---- P1-3 search / P1-4 bulk / P2-1 delete guard -------------------------- #


def test_search_sessions_filters_and_paginates(client, patch_build_model):
    patch_build_model(script(text="ok"))
    for title in ("Trending report", "trending notes", "Unrelated"):
        _post_session(client, title=title)

    r = client.get("/api/sessions/search", params={"q": "trending"})
    data = r.json()
    assert r.status_code == 200 and data["ok"]
    assert data["total"] == 2
    assert all("trending" in s["title"].lower() for s in data["sessions"])

    page = client.get("/api/sessions/search", params={"q": "trending", "limit": 1, "offset": 1}).json()
    assert page["total"] == 2 and len(page["sessions"]) == 1


def test_bulk_archive_and_unarchive(client, patch_build_model):
    from ginno_runtime.session_meta import _session_meta_patch

    patch_build_model(script(text="ok"))
    session = _post_session(client).json()
    a = session["id"]
    b = _post_session(client).json()["id"]
    _session_meta_patch("default", a, {"archived": True, "archived_auto": True}, touch=False)

    r = client.post("/api/sessions/bulk", json={"action": "archive", "ids": [a, b]}).json()
    assert set(r["done"]) == {a, b} and r["skipped"] == []
    index = {m["id"]: m for m in json.loads(paths.session_index_path("default").read_text())}
    assert index[a]["archived"] is True and index[b]["archived"] is True
    assert index[a]["archived_auto"] is False
    assert index[a]["updated"] == session["updated"]

    r = client.post("/api/sessions/bulk", json={"action": "unarchive", "ids": [a]}).json()
    assert r["done"] == [a]
    index = {m["id"]: m for m in json.loads(paths.session_index_path("default").read_text())}
    assert index[a]["archived"] is False


def test_bulk_delete_skips_referenced_sessions(client, patch_build_model):
    patch_build_model(script(text="ok"))
    from ginno_runtime.teams import store as team_store

    referenced = _post_session(client).json()["id"]
    free = _post_session(client).json()["id"]
    team_store.create_team("default", "T", referenced)

    r = client.post("/api/sessions/bulk", json={"action": "delete", "ids": [referenced, free]}).json()
    assert r["done"] == [free]
    assert r["skipped"][0]["id"] == referenced
    assert r["skipped"][0]["reason"] == "referenced"
    assert r["skipped"][0]["references"]

    # The single-delete endpoint refuses too (409) unless forced.
    d = client.delete(f"/api/sessions/{referenced}")
    assert d.status_code == 409
    assert d.json()["references"]
    assert client.delete(f"/api/sessions/{referenced}?force=1").json()["ok"] is True


def test_delete_ignores_run_history_refs(client, patch_build_model):
    """runs-*.jsonl 是追加式历史，不再阻止删除：删掉后 heal 当场清引用并标
    session_missing。回归：定时任务每日 fork 的会话曾在「清理已归档」里永远
    删不掉（bulk 按 referenced 跳过），而单删又因前端吞 409 假装成功。"""
    patch_build_model(script(text="ok"))
    import time

    from ginno_runtime import schedule_store

    sid = _post_session(client).json()["id"]
    sid2 = _post_session(client).json()["id"]
    day = time.strftime("%Y-%m-%d")
    runs_dir = paths.schedule_runs_dir()
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"runs-{day}.jsonl").write_text(
        json.dumps({"run_id": "sr-1", "session_id": sid}) + "\n"
        + json.dumps({"run_id": "sr-2", "session_id": sid2}) + "\n",
        encoding="utf-8",
    )

    # 单删不再 409；bulk（清理已归档走它）同样放行 run-history 引用的会话。
    assert client.delete(f"/api/sessions/{sid}").json()["ok"] is True
    r = client.post("/api/sessions/bulk", json={"action": "delete", "ids": [sid2]}).json()
    assert r["skipped"] == [] and r["done"] == [sid2]
    # 删除收尾：run 日志引用被 heal_dead_session_refs 立即清掉（单删与 bulk 都触发）。
    rows = schedule_store.load_day(day)
    assert all(r["session_id"] is None and r.get("session_missing") for r in rows)


def test_diagnostics_reports_sections(client):
    data = client.get("/api/diagnostics").json()
    assert data["ok"] is True
    assert set(data["sections"]) == {"data", "tasks", "runtime", "contracts", "shell", "web"}
    assert data["sections"]["contracts"]["missing_routes"] == []


def test_fork_endpoint_copies_session(client, patch_build_model):
    """POST /api/sessions/{id}/fork（侧栏扇形菜单入口）：新建副本 + 双向
    标记 + 返回 new_id；重复调用幂等返回既有副本（existing）。"""
    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]

    async def fake_seed(parent_id, child_id, slug, brief):
        return 2

    import ginno_runtime.subagent_scheduler as sched

    orig = sched._seed_fork_history
    sched._seed_fork_history = fake_seed
    try:
        r = client.post(f"/api/sessions/{sid}/fork").json()
    finally:
        sched._seed_fork_history = orig
    assert r["ok"] is True and r["new_id"] and r["new_id"] != sid
    assert r["copied"] == 2

    # 幂等：再 fork 返回既有副本
    try:
        r2 = client.post(f"/api/sessions/{sid}/fork").json()
    finally:
        sched._seed_fork_history = orig
    assert r2["ok"] is True and r2["new_id"] == r["new_id"] and r2.get("existing") is True

    # 未知会话 → not_found
    assert client.post("/api/sessions/nosuch/fork").json()["error"] == "not_found"


@pytest.mark.parametrize("source_state", ["live", "cold", "disabled", "lower_cap"])
def test_fork_copies_history_with_a_compatible_model_and_effort(client, patch_build_model, source_state):
    from langchain_core.messages import AIMessage, HumanMessage

    from ginno_runtime import providers
    from ginno_runtime.session_meta import _find_meta

    ordinary = {"id": "ordinary", "enabled": True, "protocol": "anthropic", "models": ["fixture/flash"],
                "default_model": "fixture/flash"}
    model = "codex/fixture-sol"
    tagged = {"id": "tagged", "enabled": True, "protocol": "openai-responses", "models": [model],
              "default_model": model, "model_tags": {model: {"tag": "codex", "max_effort": "ultra"}}}
    providers.save_configs([ordinary, tagged], "ordinary")
    patch_build_model(script(text="Unused: copy uses the stored conversation"))
    assert "Unsupported thinking effort" in _post_session(client, thinking_effort="ultra").json()["error"]
    source = _post_session(client, provider="tagged", model=model, thinking_effort="ultra").json()
    assert source["ok"], source
    assert source["thinking_effort"] == "ultra"
    sid = source["id"]
    graph = server._SESSIONS[sid]["graph"]
    client.portal.call(graph.aupdate_state, {"configurable": {"thread_id": sid}}, {"messages": [
        HumanMessage(content="Keep this question in the copy", id="fork-source-question"),
        AIMessage(content="Keep this answer in the copy", id="fork-source-answer"),
    ]}, "agent")
    expected = ("tagged", model, "ultra")
    if source_state == "cold":
        server._SESSIONS.pop(sid)
    elif source_state == "disabled":
        providers.save_configs([ordinary, {**tagged, "enabled": False}], "ordinary")
        expected = ("ordinary", "fixture/flash", "auto")
    elif source_state == "lower_cap":
        providers.save_configs([ordinary, {**tagged, "model_tags": {model: {"tag": "codex", "max_effort": "max"}}}], "ordinary")
        expected = ("tagged", model, "auto")

    result = client.post(f"/api/sessions/{sid}/fork").json()
    assert result["ok"], result
    assert result["copied"] == 2
    child = result["new_id"]
    copied = client.get(f"/api/sessions/{child}").json()
    assert (copied["provider"], copied["model"], copied["thinking_effort"]) == expected
    history = client.get(f"/api/sessions/{child}/history").json()["messages"]
    blocks = [block.get("text") for row in history for block in row["blocks"] if block["kind"] == "text"]
    assert "Keep this question in the copy" in blocks
    assert "Keep this answer in the copy" in blocks
    meta, _ = _find_meta(sid)
    assert (meta["provider"], meta["model"], meta["thinking_effort"]) == ("tagged", model, "ultra")
    assert client.post(f"/api/sessions/{sid}/fork").json() == {"ok": True, "new_id": child, "existing": True}


def test_saved_codex_effort_by_config_and_switch_reset(client, monkeypatch):
    from ginno_runtime import providers, server_shared as shared
    from ginno_runtime.api import sessions
    from ginno_runtime.session_meta import _session_meta_patch

    model = "codex/gpt-6.2-sol"
    cfg = {"enabled": True, "models": [model, "alias"], "default_model": model}
    tagged = {**cfg, "id": "tagged", "model_tags": {
        model: {"tag": "codex", "max_effort": "ultra"}, "alias": {"tag": "codex"},
    }}
    ordinary = {**cfg, "id": "ordinary"}
    providers.save_configs([tagged, ordinary], "tagged")
    calls = []

    def fake_build(provider, model=None, *, session_id=None, thinking_effort=None):
        calls.append((provider, model, thinking_effort))
        return object()

    monkeypatch.setattr(sessions, "build_model", fake_build)
    pushed = []

    async def fake_push(sid, event, data):
        pushed.append(data)

    monkeypatch.setattr(shared, "_push_session_event", fake_push)
    body = {"project_slug": "default", "workspace": "", "thinking_effort": "ultra"}
    assert not client.post("/api/sessions", json={**body, "provider": "ordinary"}).json()["ok"]
    assert not client.post("/api/sessions", json={**body, "model": "alias"}).json()["ok"]
    created = client.post("/api/sessions", json=body).json()
    assert created["thinking_effort"] == "ultra"
    sid = created["id"]
    assert calls[-1] == ("tagged", model, "ultra")
    sessions._SESSIONS.pop(sid)
    assert sessions._ensure_session(sid)["thinking_effort"] == "ultra"
    assert calls[-1] == ("tagged", model, "ultra")

    def switch(**patch):
        return client.patch(f"/api/sessions/{sid}", json=patch).json()

    assert switch(thinking_effort="high")["session"]["thinking_effort"] == "high"
    assert switch(provider="ordinary")["session"]["thinking_effort"] == "auto"
    assert pushed[-1]["effort_reset"] is True
    assert calls[-1] == ("ordinary", model, None)
    assert switch(provider="tagged", thinking_effort="ultra")["ok"]
    assert not switch(provider="ordinary", thinking_effort="ultra")["ok"]
    assert sessions._SESSIONS[sid]["model_provider"] == "tagged"
    assert switch(provider="ordinary", thinking_effort="high")["session"]["thinking_effort"] == "high"
    assert pushed[-1]["effort_reset"] is False
    assert switch(provider="tagged", thinking_effort="ultra")["ok"]
    assert switch(model="alias")["session"]["thinking_effort"] == "auto"
    assert not switch(thinking_effort="low")["ok"]
    assert switch(model=model)["ok"]
    sessions._SESSIONS.pop(sid)
    _session_meta_patch("default", sid, {"thinking_effort": "off"})
    assert sessions._ensure_session(sid)["thinking_effort"] == "low"
    assert switch(provider="ordinary", thinking_effort="off")["ok"]
    sessions._SESSIONS.pop(sid)
    assert sessions._ensure_session(sid)["thinking_effort"] == "off"


def test_save_model_config_revalidates_current_turn_on_next_call(client, monkeypatch):
    from ginno_runtime import providers, server_shared as shared
    from ginno_runtime.api import sessions

    model = "manual-model"
    tagged = {"id": "tagged", "enabled": True, "models": [model],
              "model_tags": {model: {"tag": "codex", "max_effort": "ultra"}}}
    providers.save_configs([tagged], "tagged")
    calls = []

    def fake_build(provider, model=None, *, session_id=None, thinking_effort=None):
        calls.append((provider, model, thinking_effort))
        return object()

    monkeypatch.setattr(sessions, "build_model", fake_build)
    sid = _post_session(client, thinking_effort="high").json()["id"]
    entry = sessions._SESSIONS[sid]
    getter = shared.make_session_model_getter(sid, entry["model"])
    inflight_model = getter()
    shared._RUNNING_TURNS[sid] = "current-turn"
    saved = client.put("/api/model_configs", json={"configs": [{**tagged, "model_tags": {}}]}).json()
    assert saved["ok"] is True
    assert shared._RUNNING_TURNS[sid] == "current-turn"
    assert sessions._SESSIONS[sid] is entry
    assert entry["thinking_effort"] == "auto"
    assert calls[-1] == ("tagged", model, None)
    assert getter() is not inflight_model
    assert client.get(f"/api/sessions/{sid}").json()["thinking_effort"] == "auto"


def test_fork_retains_only_active_turns(client, patch_build_model, monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage

    from ginno_runtime import checkpointer as ck

    patch_build_model(script(text="ok"))
    sid = _post_session(client).json()["id"]
    graph = server._SESSIONS[sid]["graph"]
    config = {"configurable": {"thread_id": sid}}
    client.portal.call(graph.aupdate_state, config, {"messages": [
        HumanMessage(content="discarded question", id="q"), AIMessage(content="discarded answer", id="a"),
    ]}, "agent")
    live = [
        HumanMessage(content="[conversation summary] compressed", id="summary"),
        HumanMessage(content="keep", id="user"),
        AIMessage(content="", id="call", tool_calls=[{"name": "read_file", "args": {}, "id": "pair"}]),
        ToolMessage(content="result", tool_call_id="pair", id="tool"),
        HumanMessage(content="[compact] recent summary", id="mid"),
    ]
    client.portal.call(graph.aupdate_state, config, {"messages": [RemoveMessage(id="q"), RemoveMessage(id="a"), *live]}, "agent")
    monkeypatch.setattr(ck, "_TAIL_WINDOW_MIN_B", 256)
    result = client.post(f"/api/sessions/{sid}/fork").json()
    assert result["copied"] == len(live)
    child = result["new_id"]
    copied = ck.FileCheckpointer("default").fork_messages(child)[1:]
    assert [m.content for m in copied] == [m.content for m in live]
    assert not {m.id for m in copied} & {m.id for m in live}
    assert copied[2].tool_calls[0]["id"] == copied[3].tool_call_id == "pair"
