"""P11-03：万条会话列表的装饰复杂度与只读口径（回归）。

现象：100 角色 × 1 万会话时 ``GET /api/sessions`` 约 274s。根因是 ``_with_remote_peer_name``
对**每一行**调 ``_find_meta``（深拷贝所有项目的全部索引行）再读一次角色 JSON——随会话数
二次方增长。修复后列表用一次性的只读表 + 角色存在性缓存；这里用确定性的调用计数钉住
「每行零次全量扫描」，并逐字段对照单条路径（``GET /api/sessions/{id}``）的输出。
"""

from __future__ import annotations

from contextvars import ContextVar

import pytest

from ginno_runtime import session_meta
from ginno_runtime.agents import registry
from ginno_runtime.api.sessions import crud
from ginno_runtime.session_sync import authority

pytestmark = pytest.mark.api

N = 300


def _seed(n: int = N) -> list[dict]:
    rows = []
    for i in range(n):
        row = {"id": f"s{i:04d}", "title": f"会话 {i}", "type": "main", "project_slug": "default",
               "created_at": 1.0, "updated": float(i), "workspace": "/tmp/ws", "agent_id": "dev"}
        if i == 3:   # 跨设备镜像：只读副本，无执行方
            row["sync_import"] = {"readonly": True, "source_session": "x"}
        if i == 5:   # 已移交：执行权在另一台设备
            row["sync_authority"] = {"lineage": "d0/l5", "writable": False, "epoch": 4,
                                     "holder": "linux-box", "holder_id": "d1"}
        if i == 7:   # 移交后收回：可写，不得标只读
            row["sync_authority"] = {"lineage": "d0/l7", "writable": True, "epoch": 9}
        if i == 9:   # 绑定角色已删除 → 个人会话身份只读（与同步只读无关）
            row["agent_id"] = "ghost-agent"
        if i == 11:  # 没有身份的旧会话
            row.pop("agent_id")
        if i == 13:  # 远端会话：不做身份只读判定，但补远端显示名
            row.update(remote_peer="peer-lab", agent_id="ghost-agent")
        rows.append(row)
    session_meta._session_meta_rewrite_all("default", rows)
    return rows


@pytest.fixture()
def _counted(monkeypatch):
    """记录全量索引扫描与角色文件读取的次数。"""
    # TestClient propagates context into its request task. The lifespan scheduler
    # runs concurrently and also resolves agents, but outside this request.
    counting = ContextVar("count_session_list", default=False)
    calls = {"find_meta": 0, "get_agent": 0}
    real_find, real_get = session_meta._find_meta, registry.get_agent

    def find(sid):
        if counting.get():
            calls["find_meta"] += 1
        return real_find(sid)

    def get(aid):
        if counting.get():
            calls["get_agent"] += 1
        return real_get(aid)

    monkeypatch.setattr(session_meta, "_find_meta", find)
    monkeypatch.setattr(registry, "get_agent", get)
    return counting, calls


def test_authority_table_matches_per_session_lookup(client):
    _seed()
    table = authority.readonly_table()
    assert set(table) == {"s0003", "s0005"}
    assert table["s0003"] == ("sync_readonly", "")
    assert table["s0005"] == ("sync_handoff", "linux-box")
    for row in session_meta._session_meta_list("default"):
        per = (authority.readonly_reason(row["id"]), authority.holder_name(row["id"]))
        got = table.get(row["id"])
        assert (got or (None, "")) == per, row["id"]


def test_session_list_does_not_scan_the_index_per_row(client, _counted):
    _seed(50)
    counting, calls = _counted
    token = counting.set(True)
    try:
        listed = client.get("/api/sessions?project_slug=default").json()
    finally:
        counting.reset(token)
    assert len(listed) == 50
    # 每行一次全量扫描（旧实现 = 50 次 _find_meta，每个角色一次文件读）必须归零：
    # 只读表一次建表 + 每个不同角色恰读一次（dev / ghost-agent）。
    assert calls["find_meta"] == 0
    assert calls["get_agent"] == 2


def test_list_rows_match_the_single_session_payload_field_by_field(client):
    _seed(40)
    by_id = {r["id"]: r for r in client.get("/api/sessions?project_slug=default").json()}
    assert len(by_id) == 40
    for sid, row in by_id.items():
        single = client.get(f"/api/sessions/{sid}").json()
        assert row == single, sid


def test_readonly_and_identity_verdicts_in_the_list(client):
    _seed(20)
    by_id = {r["id"]: r for r in client.get("/api/sessions?project_slug=default").json()}
    # 正：同步只读副本 / 已移交
    assert by_id["s0003"]["sync_readonly"] is True and not by_id["s0003"].get("sync_readonly_holder")
    assert by_id["s0005"]["sync_readonly"] is True
    assert by_id["s0005"]["sync_readonly_holder"] == "linux-box"
    # 反：普通、移交后收回、角色只读/无身份/远端——都不带同步只读
    for sid in ("s0000", "s0007", "s0009", "s0011", "s0013"):
        assert "sync_readonly" not in by_id[sid], sid
    # 身份只读与同步只读互不串线
    assert by_id["s0009"]["agent_readonly"] == "AGENT_UNAVAILABLE"
    assert by_id["s0011"]["agent_readonly"] == "SESSION_AGENT_UNBOUND"
    assert "agent_readonly" not in by_id["s0000"]
    assert "agent_readonly" not in by_id["s0003"] and "agent_readonly" not in by_id["s0013"]
    assert by_id["s0013"]["remote_peer_name"] == "peer-lab"  # 未配对的 peer 回 slug


def test_stale_in_memory_entry_still_follows_the_index(client):
    """内存里的创建期条目看不到之后写进索引的移交记录：列表必须按索引判只读。"""
    from ginno_runtime.server_shared import _SESSIONS

    rows = _seed(3)
    _SESSIONS["s0000"] = {**rows[0], "graph": object()}
    try:
        session_meta._session_meta_patch("default", "s0000", touch=False, patch={
            "sync_authority": {"lineage": "d0/l0", "writable": False, "epoch": 3,
                               "holder": "mac-studio", "holder_id": "d9"}})
        row = {r["id"]: r for r in client.get("/api/sessions?project_slug=default").json()}["s0000"]
        assert row["sync_readonly"] is True and row["sync_readonly_holder"] == "mac-studio"
    finally:
        _SESSIONS.pop("s0000", None)


def test_ctx_and_single_path_agree_on_every_row(client):
    rows = _seed(30)
    for m in rows:
        base = dict(crud.public_session_meta(m))
        assert (crud._with_remote_peer_name(dict(base))
                == crud._with_remote_peer_name(dict(base), crud._ListDecor())), m["id"]


def test_turn_guard_and_list_share_the_verdict(client):
    """列表说只读 ⇔回合守卫的判定（authority.readonly_reason）非空。"""
    _seed(30)
    by_id = {r["id"]: r for r in client.get("/api/sessions?project_slug=default").json()}
    for sid, row in by_id.items():
        assert bool(row.get("sync_readonly")) == (authority.readonly_reason(sid) is not None), sid
