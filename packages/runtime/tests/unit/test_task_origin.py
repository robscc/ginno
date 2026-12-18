"""Unit: 后台任务发起身份（agent-product-review 技术方案 §8.2 · P13）。

覆盖 P13-01/03/04/05/06 的 runtime 侧断言：

* 四类来源按真实来源固化（成员+团队 / 团队·未指定 / 系统 / 未知），系统与
  历史缺失绝不误标为当前默认人；
* 身份在创建点从可信 ``origin_session`` 固化，改名后仍指向同 ID，快照不动；
* 旧记录补全只认结构性证据（团队名册 + 团队/实例创建时间不晚于任务）：个人
  会话（含曾换绑）、无来源、名册事后重挂一律 unknown，不猜当前人/默认人/system；
  补全只合并 origin 字段、不覆盖可信身份、不踩并发写入；详情先于列表访问也一致；
  重启后标签保留；
* 显示侧同名附短 ID、角色/团队失效回退快照；
* ``check_session_control`` / 任务归属不变：受限会话经 bg_* 工具层停止/删除零成功、
  日志五条读取路径（tail/full/snapshot/since）零次读到 spool，任务照常运行；
  本机用户 REST 日志/停止/删除权限不变（公共查看不扩大控制）。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ginno_runtime import session_meta
from ginno_runtime.agents import registry as agent_registry
from ginno_runtime.tasks import get_registry, reset_registry
from ginno_runtime.tasks import origin as task_origin
from ginno_runtime.tasks import store as task_store
from ginno_runtime.teams import store as team_store

pytestmark = pytest.mark.unit

_NOW = time.time()
_WS = Path("/tmp")


@pytest.fixture(autouse=True)
def _fresh(isolated_home: Path):
    reset_registry()
    yield
    reset_registry()


def _agent(agent_id: str, name: str) -> None:
    if agent_registry.get_agent(agent_id) is None:
        agent_registry.create_agent({"id": agent_id, "name": name})


def _session(sid: str, *, agent_id: str | None = None, type: str = "", **kw) -> None:
    meta = {"id": sid, "title": f"title-{sid}", "type": type, "created": _NOW, "updated": _NOW}
    meta.update(kw)
    if agent_id:
        meta["agent_id"] = agent_id
    session_meta._session_meta_upsert("default", meta)


def _team(name: str, main_sid: str, members: list[tuple[str, str, str]], *,
          rewind: bool = True) -> str:
    """members: [(agent_id, session_id, display_name)]。

    ``rewind``（默认）：把团队与成员实例的 ``created`` 回拨一小时——模拟
    「编制早已存在、旧任务之后才发起」的真实历史。要构造「任务早于编制」
    的重挂场景传 ``rewind=False``（保留真实创建时刻）。
    """
    team = team_store.create_team(name, "default", main_sid)
    assert team is not None
    for agent_id, sid, display in members:
        _session(sid, agent_id=agent_id, type="team-member", parent_session_id=main_sid)
        assert team_store.add_member(team["id"], agent_id, sid, display_name=display) is not None
    if rewind:
        _rewind(str(team["id"]), _NOW - 3600)
    return str(team["id"])


def _rewind(team_id: str, stamp: float) -> None:
    data = team_store._read(team_id)
    data["created"] = stamp
    for m in data.get("members") or []:
        m["created"] = stamp
    team_store._write(team_id, data)


# --------------------------------------------------------------------------- #
# P13-03 来源分类
# --------------------------------------------------------------------------- #

def test_resolve_classifies_real_sources_without_guessing():
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", agent_id="devo")
    _session("s-sub", type="subagent", parent_session_id="s-devo")  # 子会话没记 agent
    _session("s-orphan")  # 会话在、但没有智能体
    _session("s-main")
    _team("研发群", "s-main", [("reso", "s-member", "研究員一号")])

    assert task_origin.resolve_from_session("s-devo") == {
        "origin_kind": "agent", "origin_agent_id": "devo",
        "origin_agent_name_snapshot": "开发助手",
        "origin_team_id": None, "origin_team_name_snapshot": None, "origin_member_id": None,
    }
    # 子任务优先实际发起身份：沿 parent_session_id 一跳到父会话的智能体
    sub = task_origin.resolve_from_session("s-sub")
    assert sub["origin_kind"] == "agent" and sub["origin_agent_id"] == "devo"

    member = task_origin.resolve_from_session("s-member")
    assert member["origin_kind"] == "member"
    assert member["origin_agent_id"] == "reso"
    assert member["origin_agent_name_snapshot"] == "研究員一号"
    assert member["origin_team_name_snapshot"] == "研发群"
    assert member["origin_member_id"]

    team_only = task_origin.resolve_from_session("s-main")
    assert team_only["origin_kind"] == "team"
    assert team_only["origin_agent_id"] is None  # 未指定成员 → 不借主会话 persona
    assert team_only["origin_team_name_snapshot"] == "研发群"

    assert task_origin.resolve_from_session(None)["origin_kind"] == "system"
    # 会话已删 / 会话无智能体 → 未知；绝不落到默认人（dev 是目录里第一个角色）
    assert task_origin.resolve_from_session("s-gone")["origin_kind"] == "unknown"
    assert task_origin.resolve_from_session("s-orphan") == {
        "origin_kind": "unknown", "origin_agent_id": None,
        "origin_agent_name_snapshot": None, "origin_team_id": None,
        "origin_team_name_snapshot": None, "origin_member_id": None,
    }


# --------------------------------------------------------------------------- #
# P13-01/04 创建点固化 + 改名后仍指向同 ID
# --------------------------------------------------------------------------- #

def _spawn(sid: str | None, cmd: str = "sleep 30") -> dict:
    return get_registry().spawn(command=cmd, title=cmd, cwd=None, origin_session=sid, origin_turn=None)


def test_spawn_stamps_origin_and_survives_rename(isolated_home: Path):
    _agent("devo", "开发助手")
    _session("s-devo", agent_id="devo")
    rec = _spawn("s-devo")
    assert rec["origin_kind"] == "agent" and rec["origin_agent_id"] == "devo"
    assert rec["origin_agent_name_snapshot"] == "开发助手"
    assert task_store.read_index()[rec["id"]]["origin_agent_id"] == "devo"

    # 改名：快照是发起时的名字，显示侧按 ID 解析到最新名称
    agent_registry.update_agent("devo", {"name": "开发助手二号"})
    view = task_origin.OriginCatalog().view(rec)
    assert rec["origin_agent_name_snapshot"] == "开发助手"
    assert view["agent_id"] == "devo" and view["agent_name"] == "开发助手二号"
    assert view["name_source"] == "live"

    system = _spawn(None)
    assert system["origin_kind"] == "system" and system["origin_agent_id"] is None
    unknown = _spawn("s-gone")
    assert unknown["origin_kind"] == "unknown"


def test_external_and_shell_handoff_are_stamped():
    _agent("reso", "研究员")
    _session("s-reso", agent_id="reso")
    reg = get_registry()
    ext = reg.register_external({"origin_session": "s-reso", "title": "mcp"})
    assert ext["origin_kind"] == "agent" and ext["origin_agent_id"] == "reso"
    sys_ext = reg.register_external({"title": "sys"})
    assert sys_ext["origin_kind"] == "system"

    # shell 接管：transfer() 构造的 record 经 adopt_shell 固化（与 shell_handoff.transfer 同形）
    import threading

    rec = {"id": "t_sh01", "source": "shell_handoff", "title": "make", "command": "make",
           "cwd": "/tmp", "pid": 99999999, "origin_session": "s-reso", "origin_turn": "turn1",
           "tool_use_id": "c1", "notify": False, "status": "running", "mode": "run",
           "started_at": _NOW, "created_at": _NOW, "ended_at": None, "exit_code": None,
           "timeout_s": None, "detached": False}

    async def scenario():
        handed = reg.adopt_shell(dict(rec), threading.Event(), asyncio.ensure_future(asyncio.sleep(0.01)))
        assert handed["origin_kind"] == "agent" and handed["origin_agent_id"] == "reso"
        assert reg.get("t_sh01")["origin_agent_id"] == "reso"
        assert task_store.read_index()["t_sh01"]["origin_agent_id"] == "reso"
        reg.finish_shell_handoff("t_sh01", "stopped", None)

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# P13-03/04 历史兼容：批量补全 + 重启保留
# --------------------------------------------------------------------------- #

def _legacy_index(base: float | None = None) -> None:
    """升级前写的记录：只有 origin_session，没有任何 origin_* 字段。

    任务发起于一分钟内（``_NOW - n``）；配合 ``_team`` 的回拨，编制早于任务。
    要构造「任务早于编制」的重挂场景就显式传更早的 base。
    """
    base = _NOW if base is None else base
    idx = {
        # 个人会话：现在绑定 devo
        "t_old1": {"id": "t_old1", "status": "finished", "exit_code": 0, "started_at": base - 50,
                   "ended_at": base - 40, "origin_session": "s-devo"},
        # 曾换绑的个人会话：先绑 devo，后来改成 reso（旧任务是谁发起的无从得知）
        "t_oldr": {"id": "t_oldr", "status": "finished", "exit_code": 0, "started_at": base - 45,
                   "ended_at": base - 41, "origin_session": "s-rebound"},
        "t_old2": {"id": "t_old2", "status": "finished", "exit_code": 0, "started_at": base - 30,
                   "ended_at": base - 20, "origin_session": "s-deleted"},
        # 没有来源会话
        "t_old3": {"id": "t_old3", "status": "finished", "exit_code": 0, "started_at": base - 10,
                   "ended_at": base - 5},
        # 团队主会话 / 成员实例会话
        "t_old4": {"id": "t_old4", "status": "finished", "exit_code": 0, "started_at": base - 9,
                   "ended_at": base - 5, "origin_session": "s-main"},
        "t_old5": {"id": "t_old5", "status": "finished", "exit_code": 0, "started_at": base - 8,
                   "ended_at": base - 5, "origin_session": "s-member"},
    }
    task_store.write_index(idx)
    for tid, rec in idx.items():
        task_store.write_meta(tid, rec)


def test_legacy_backfill_keeps_unknown_without_creation_time_evidence(monkeypatch):
    """旧记录没有创建时的身份证据：个人会话（含曾换绑）与无来源一律 unknown。"""
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", agent_id="devo")
    _session("s-rebound", agent_id="devo")
    _team("研发群", "s-main", [("reso", "s-member", "研究員一号")])
    _legacy_index()
    # 「曾换绑」：任务写盘之后会话才被改成 reso（ws/invoke 的 agent_override 路径）
    session_meta._session_meta_patch("default", "s-rebound", {"agent_id": "reso"})
    reg = get_registry()
    items = {r["id"]: r for r in reg.list()}

    assert items["t_old1"] == {**items["t_old1"], **task_origin.unknown_origin()}
    assert items["t_old1"]["origin_kind"] == "unknown" and items["t_old1"]["origin_agent_id"] is None
    assert items["t_oldr"]["origin_kind"] == "unknown"  # 当前身份 reso 也不是发起人证据
    assert items["t_oldr"]["origin_agent_id"] is None
    assert items["t_old2"]["origin_kind"] == "unknown"  # 来源会话已删
    assert items["t_old3"]["origin_kind"] == "unknown"  # 从来没有会话：不猜 system
    assert items["t_old3"]["origin_kind"] != "system"
    # 结构性归属可信：团队主会话 / 成员实例
    assert items["t_old4"]["origin_kind"] == "team" and items["t_old4"]["origin_agent_id"] is None
    assert items["t_old4"]["origin_team_name_snapshot"] == "研发群"
    assert items["t_old5"]["origin_kind"] == "member" and items["t_old5"]["origin_agent_id"] == "reso"
    assert items["t_old5"]["origin_agent_name_snapshot"] == "研究員一号"

    # 持久化到 index：重启不重算，且没有任何一条被标成当前默认人 devo
    idx = task_store.read_index()
    assert idx["t_old1"]["origin_kind"] == idx["t_oldr"]["origin_kind"] == "unknown"
    assert idx["t_old3"]["origin_kind"] == "unknown"
    assert idx["t_old4"]["origin_kind"] == "team" and idx["t_old5"]["origin_kind"] == "member"
    assert not any(r.get("origin_agent_id") == "devo" for r in idx.values())

    calls = []
    monkeypatch.setattr(task_origin.OriginCatalog, "resolve_legacy",
                        lambda self, sid: calls.append(sid) or task_origin.unknown_origin())
    again = {r["id"]: r for r in reg.list()}
    assert calls == []  # 已固化：不再解析
    assert again["t_old5"]["origin_kind"] == "member"


def test_legacy_roster_remount_is_not_ownership_evidence():
    """名册可重挂，不能独立证明历史归属（P13-03 / 技术方案 §8.2）。

    任务发起在先（old - 5）、编制变化在后——这些旧记录全部保持 unknown：
    * 建队时把既有个人会话指成主会话（POST /api/teams main_session_id）；
    * 成员实例在任务之后才创建，同一会话被挂进去（add_member）；
    * 既有非成员会话被挂进早已存在的实例（member_add_session，type 不是
      team-member）；
    * 旧记录缺 started_at（无时间证据）。
    对照：同一份回拨过的老编制里，成员自己会话的旧任务仍是 member。
    """
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    old = time.time() - 100
    _session("s-person", agent_id="devo", created=old - 50, updated=old - 50)   # 早已存在的个人会话
    _session("s-remount", agent_id="devo", created=old - 50, updated=old - 50)
    _session("s-later", agent_id="devo", created=old - 50, updated=old - 50)    # 早已存在的非成员会话
    old_team = _team("老团队", "s-main0", [("reso", "s-m0", "老成员")])         # 回拨：早于任务
    _legacy_index(old)
    extra = {
        "t_rem_main": {"id": "t_rem_main", "status": "finished", "exit_code": 0, "started_at": old - 5,
                       "ended_at": old - 4, "origin_session": "s-person"},
        "t_rem_member": {"id": "t_rem_member", "status": "finished", "exit_code": 0, "started_at": old - 5,
                         "ended_at": old - 4, "origin_session": "s-remount"},
        "t_rem_later": {"id": "t_rem_later", "status": "finished", "exit_code": 0, "started_at": old - 5,
                        "ended_at": old - 4, "origin_session": "s-later"},
        "t_old_member": {"id": "t_old_member", "status": "finished", "exit_code": 0, "started_at": old - 5,
                         "ended_at": old - 4, "origin_session": "s-m0"},
        "t_nostart": {"id": "t_nostart", "status": "finished", "exit_code": 0,
                      "origin_session": "s-m0"},
    }
    task_store.write_index({**task_store.read_index(), **extra})
    for tid, rec in extra.items():
        task_store.write_meta(tid, rec)

    # 编制变化（全部晚于上面的任务）
    assert _team("后建团队", "s-person", [], rewind=False)      # 既有会话被指成主会话
    late_team = _team("晚建团队", "s-main9", [("reso", "s-remount", "重挂成员")], rewind=False)
    instance = team_store.list_members(late_team)[0]["instance_id"]
    assert team_store.member_add_session(old_team, team_store.list_members(old_team)[0]["instance_id"],
                                         "s-later") is not None

    items = {r["id"]: r for r in get_registry().list()}
    assert items["t_rem_main"]["origin_kind"] == "unknown", "事后被指成主会话的会话不是团队任务的证据"
    assert items["t_rem_main"]["origin_team_id"] is None
    assert items["t_rem_member"]["origin_kind"] == "unknown", "实例晚于任务创建：重挂不算证据"
    assert items["t_rem_member"]["origin_agent_id"] is None
    assert items["t_rem_later"]["origin_kind"] == "unknown", "非成员会话事后挂进名册不算证据"
    assert items["t_rem_later"]["origin_agent_id"] is None
    assert items["t_nostart"]["origin_kind"] == "unknown", "缺发起时间即无证据"
    # 名册确实命中（证明是时间/类型证据在起作用，不是名册没挂上）
    assert team_store.team_of_session("s-person")[1] is None
    assert team_store.team_of_session("s-remount")[1]["agent_id"] == "reso"
    assert team_store.team_of_session("s-later")[1]["agent_id"] == "reso"
    assert instance and team_store.team_of_session("s-remount")[1]["instance_id"] == instance
    # 对照：编制早于任务的成员会话 → member（创建点之外的唯一可信历史归属）
    assert items["t_old_member"]["origin_kind"] == "member"
    assert items["t_old_member"]["origin_agent_id"] == "reso"
    assert items["t_old_member"]["origin_team_id"] == old_team
    idx = task_store.read_index()
    assert idx["t_old_member"]["origin_kind"] == "member"
    assert not any(idx[t]["origin_kind"] in ("team", "member") for t in
                   ("t_rem_main", "t_rem_member", "t_rem_later", "t_nostart"))


def test_legacy_backfill_persisted_only_on_index_not_meta():
    """补全只写 index（活任务另同步内存 record）；不重写任务目录里的 meta.json 快照。"""
    _legacy_index()
    get_registry().list()
    meta = json.loads(task_store.meta_path("t_old1").read_text(encoding="utf-8"))
    assert "origin_kind" not in meta
    assert task_store.read_index()["t_old1"]["origin_kind"] == "unknown"


def test_detail_first_then_list_are_consistent():
    """详情先于列表被访问：同一条旧记录两处 origin 字段逐键一致，且已落盘。"""
    _agent("reso", "研究员")
    _team("研发群", "s-main", [("reso", "s-member", "研究員一号")])
    _legacy_index()
    reg = get_registry()
    keys = task_origin.ORIGIN_KEYS
    for tid in ("t_old1", "t_old3", "t_old5"):
        detail = reg.lookup(tid)  # 详情端点路径：index 回落 + 补全
        listed = {r["id"]: r for r in reg.list()}[tid]
        assert {k: detail.get(k) for k in keys} == {k: listed.get(k) for k in keys}
        assert {k: task_store.read_index()[tid].get(k) for k in keys} == {k: detail.get(k) for k in keys}
    assert reg.lookup("t_old5")["origin_kind"] == "member"
    assert reg.lookup("t_nope404") is None and reg.try_get("t_nope404") is None
    with pytest.raises(KeyError):
        reg.get("t_nope404")
    # 历史任务不在内存：get/try_get 语义不变（只认活任务），不因补全而「复活」
    assert reg.try_get("t_old5") is None


def test_backfill_never_overwrites_trusted_origin():
    """后到的补全结果不得覆盖创建点固化（或先到补全）的可信身份。"""
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", agent_id="devo")
    _session("s-reso", agent_id="reso")
    reg = get_registry()
    rec = _spawn("s-devo")
    tid = rec["id"]
    # 列表在 stamp 之前取得的过期副本：缺 origin_kind，却晚于 stamp 才回写
    stale = {k: v for k, v in rec.items() if k not in task_origin.ORIGIN_KEYS}
    assert "origin_kind" not in stale
    reg._backfill_origin([stale])
    assert stale["origin_kind"] == "agent" and stale["origin_agent_id"] == "devo", "副本应对齐到可信身份"
    live = reg.try_get(tid)
    assert live["origin_kind"] == "agent" and live["origin_agent_id"] == "devo"
    assert task_store.read_index()[tid]["origin_agent_id"] == "devo"
    reg.stop(tid)


def test_backfill_merge_does_not_clobber_concurrent_index_writer(monkeypatch):
    """解析在锁外：期间另一写入方落盘的字段（如终态 ended_at）不能被补全踩掉。"""
    _team("研发群", "s-main", [("reso", "s-member", "研究員一号")])
    idx = {"t_late": {"id": "t_late", "status": "running", "exit_code": None, "started_at": _NOW - 3,
                      "ended_at": None, "origin_session": "s-member"}}
    task_store.write_index(idx)
    reg = get_registry()
    real = task_origin.OriginCatalog.resolve_legacy
    raced = False

    def racing(self, sid, **kw):
        nonlocal raced
        if not raced:
            raced = True
            # 与 registry 终态写入同形：锁内读-改-写整行（此刻仍无 origin 字段）
            with reg._lock:
                records = store_read()
                records["t_late"] = {**records["t_late"], "status": "finished",
                                     "exit_code": 0, "ended_at": _NOW, "dur": "1s"}
                task_store.write_index(records)
        return real(self, sid, **kw)

    def store_read():
        return task_store.read_index()

    monkeypatch.setattr(task_origin.OriginCatalog, "resolve_legacy", racing)
    row = {r["id"]: r for r in reg.list()}["t_late"]
    assert raced
    assert row["origin_kind"] == "member" and row["origin_agent_id"] == "reso"
    saved = task_store.read_index()["t_late"]
    assert saved["status"] == "finished" and saved["exit_code"] == 0
    assert saved["origin_kind"] == "member" and saved["origin_agent_id"] == "reso"
    # 之后每次读取都以落盘行为准：补全结果与并发写入并存
    assert reg.lookup("t_late") == saved


def test_creation_stamp_uses_identity_at_creation_not_before():
    """创建点 stamp 是可信的当下事实：换绑之后发起的任务记换绑后的智能体；
    换绑之前已存在的旧记录保持 unknown（两者不互相污染）。"""
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-swap", agent_id="devo")
    legacy = {"id": "t_before", "status": "finished", "exit_code": 0, "started_at": _NOW - 9,
              "ended_at": _NOW - 8, "origin_session": "s-swap"}
    task_store.write_index({"t_before": legacy})
    reg = get_registry()
    assert {r["id"]: r for r in reg.list()}["t_before"]["origin_kind"] == "unknown"
    session_meta._session_meta_patch("default", "s-swap", {"agent_id": "reso"})
    after = _spawn("s-swap")
    assert after["origin_kind"] == "agent" and after["origin_agent_id"] == "reso"
    assert task_store.read_index()["t_before"]["origin_kind"] == "unknown"
    assert task_store.read_index()["t_before"]["origin_agent_id"] is None
    reg.stop(after["id"])


def test_restart_keeps_origin_fields_on_claimed_records():
    _agent("reso", "研究员")
    _session("s-member", agent_id="reso", type="team-member")
    team = team_store.create_team("研发群", "default", "s-main")
    team_store.add_member(team["id"], "reso", "s-member", display_name="研究員一号")
    rec = {**task_origin.resolve_from_session("s-member"), "id": "t_run", "status": "running",
           "detached": False, "pid": 99999999, "started_at": _NOW - 10, "origin_session": "s-member"}
    task_store.write_index({"t_run": rec})
    task_store.write_meta("t_run", rec)

    async def scenario():
        reg = get_registry()
        reg.start()
        try:
            listed = {r["id"]: r for r in reg.list()}
            after = listed["t_run"]  # 非 detached 不认领：只在 index，经 list() 可见
            assert after["status"] == "interrupted"
            assert after["origin_kind"] == "member" and after["origin_agent_id"] == "reso"
            assert after["origin_team_name_snapshot"] == "研发群"
            assert reg.list()[0]["origin_agent_id"] == "reso"
        finally:
            await reg.stop_all()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# P13-04 重名与失效
# --------------------------------------------------------------------------- #

def test_view_duplicate_names_short_id_and_missing_fallback():
    _agent("z1", "研究员")
    _agent("z2", "研究员")
    catalog = task_origin.OriginCatalog()
    base = {"origin_kind": "agent", "origin_agent_name_snapshot": "研究员"}
    v1 = catalog.view({**base, "origin_agent_id": "z1"})
    v2 = catalog.view({**base, "origin_agent_id": "z2"})
    assert v1["name_duplicate"] and v2["name_duplicate"]
    assert v1["short_id"] == "z1" and v2["short_id"] == "z2"
    assert v1["agent_name"] == v2["agent_name"] == "研究员"

    # 角色移除 → 回退快照 + missing；团队解散 → 回退团队名快照
    team_store.create_team("研发群", "default", "s-main-x")
    team = team_store.list_teams()[0]
    agent_registry.delete_agent("z1")
    member_rec = {"origin_kind": "member", "origin_agent_id": "z1", "origin_member_id": "ai_x",
                  "origin_agent_name_snapshot": "研究員一号", "origin_team_id": team["id"],
                  "origin_team_name_snapshot": "研发群"}
    gone = task_origin.OriginCatalog().view(member_rec)
    assert gone["agent_missing"] and gone["agent_name"] == "研究員一号"
    assert gone["name_source"] == "snapshot" and gone["team_name"] == "研发群"
    team_store.delete_team(team["id"])
    catalog2 = task_origin.OriginCatalog()
    gone2 = catalog2.view(member_rec)
    assert gone2["team_missing"] and gone2["team_name"] == "研发群"

    # 归档标记来自角色目录（归档后保留标签）
    archived = SimpleNamespace(id="z2", name="研究员", to_dict=lambda: {"name": "研究员", "archived": True})
    v = task_origin.view({**base, "origin_agent_id": "z2"}, {"z2": archived}, {}, None)
    assert v["agent_archived"] is True

    unknown = catalog.view({"id": "x"})
    assert unknown["kind"] == "unknown" and unknown["agent_name"] is None
    assert unknown["name_source"] == "none"


def test_facets_and_filter_keys_count_globally():
    catalog = task_origin.OriginCatalog()
    recs = [
        {"status": "running", "origin_kind": "agent", "origin_agent_id": "devo"},
        {"status": "finished", "origin_kind": "agent", "origin_agent_id": "devo"},
        {"status": "running", "origin_kind": "system"},
        {"status": "running", "origin_kind": "team", "origin_team_id": "t_abc"},
    ]
    fs = {(f["filter"], f["filter_id"]): f for f in task_origin.facets(recs, catalog)}
    assert fs[("agent", "devo")]["running"] == 1 and fs[("agent", "devo")]["total"] == 2
    assert fs[("kind", "system")]["total"] == 1
    assert fs[("team", "t_abc")]["total"] == 1
    assert len(fs) == 3


# --------------------------------------------------------------------------- #
# P13-05 公共查看不扩大控制
# --------------------------------------------------------------------------- #

def test_visibility_does_not_widen_control():
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", agent_id="devo")
    _session("s-reso", agent_id="reso")
    reg = get_registry()
    rec = _spawn("s-devo")
    tid = rec["id"]
    # 另一会话（研究员）看得到任务，但控制门禁仍按 origin_session 拒绝
    assert reg.try_get(tid)["origin_agent_id"] == "devo"
    with pytest.raises(ValueError):
        reg.check_session_control(tid, "s-reso")
    with pytest.raises(ValueError):
        reg.check_session_control(tid, None)
    reg.check_session_control(tid, "s-devo")
    # 标签视图不携带路径/命令/源会话标题等敏感来源
    view = task_origin.OriginCatalog().view(reg.try_get(tid))
    assert set(view) == {
        "kind", "agent_id", "agent_name", "name_source", "agent_missing", "agent_archived",
        "short_id", "name_duplicate", "member_id", "team_id", "team_name", "team_missing",
    }
    reg.stop(tid)


def _text(res) -> str:
    """bg_logs 按 response_format 可能返回 (content, artifact) 或裸 content。"""
    return res[0] if isinstance(res, tuple) else res


def test_restricted_session_tool_layer_cannot_control(monkeypatch):
    """P13-05 实际授权边界（工具层）：标签可见不等于可控。

    * ``bg_stop`` / ``bg_remove`` 经 ``check_session_control``——非源会话
      一律拒绝，registry.stop/remove 零调用，任务照常运行、记录完好；
    * ``bg_logs`` 五条读取路径（默认 tail / full / tail+full / snapshot / since
      增量）共用发起会话门禁——受限会话零次读到 spool，返回里没有日志行；
    * ``bg_list`` 是公共元数据（id/状态/命令），不含日志预览；
    * 无发起会话的任务（system）同样任何会话都读不到；
    * 发起会话自己的五条路径照常可读。
    """
    _agent("devo", "开发助手")
    _agent("reso", "研究员")
    _session("s-devo", agent_id="devo")
    _session("s-reso", agent_id="reso")
    reg = get_registry()

    from ginno_runtime.tools.tasks import build_task_tools

    def tools_for(sid: str | None):
        _run, lister, logs, stop, remove = build_task_tools(workspace=str(_WS), session_id=sid)
        return (
            lambda task_id, **kw: logs.invoke({"task_id": task_id, **kw}),
            lambda task_id: stop.invoke({"task_id": task_id}),
            lambda task_id: remove.invoke({"task_id": task_id}),
            lambda: lister.invoke({}),
        )

    owner_logs, owner_stop, owner_remove, _ = tools_for("s-devo")
    other_logs, other_stop, other_remove, other_list = tools_for("s-reso")
    anon_logs, anon_stop, anon_remove, anon_list = tools_for(None)

    rec = reg.spawn(command="echo SECRET-LOG-LINE; sleep 30", title="owner task", cwd=str(_WS),
                    origin_session="s-devo", origin_turn=None, notify=False)
    tid = rec["id"]
    deadline = time.time() + 5
    while time.time() < deadline and "SECRET-LOG-LINE" not in _text(owner_logs(tid, tail=5)):
        time.sleep(0.05)
    assert "SECRET-LOG-LINE" in _text(owner_logs(tid, tail=5))

    stops: list[str] = []
    removes: list[str] = []
    real_stop, real_remove = reg.stop, reg.remove
    monkeypatch.setattr(reg, "stop", lambda task_id: stops.append(task_id) or real_stop(task_id))
    monkeypatch.setattr(reg, "remove", lambda task_id: removes.append(task_id) or real_remove(task_id))

    # 发起会话：五条路径都读到正文（授权方不受影响）
    assert "SECRET-LOG-LINE" in _text(owner_logs(tid, tail=5))
    assert "SECRET-LOG-LINE" in _text(owner_logs(tid, tail=5, full=True))
    fresh = json.loads(_text(owner_logs(tid, tail=20, snapshot=True)))
    assert "SECRET-LOG-LINE" in fresh["text"]
    delta = json.loads(_text(owner_logs(tid, tail=20, since=fresh["snapshot_id"])))
    assert "SECRET-LOG-LINE" in fresh["text"] and delta["mode"] in ("full", "delta", "reset")

    # 无发起会话的任务：任何会话（含「当前」会话）都读不到
    sys_rec = reg.spawn(command="echo SYS-SECRET; sleep 30", title="sys", cwd=str(_WS),
                        origin_session=None, origin_turn=None, notify=False)
    sys_deadline = time.time() + 5
    while time.time() < sys_deadline and "SYS-SECRET" not in task_store.read_log_tail(sys_rec["id"], 5):
        time.sleep(0.05)

    spool_reads: list[str] = []
    for name in ("read_log_tail", "read_log"):
        _real = getattr(task_store, name)

        def _spy(task_id, *_a, _real=_real, _name=name, **_k):
            spool_reads.append(f"{_name}:{task_id}")
            return _real(task_id, *_a, **_k)

        monkeypatch.setattr(task_store, name, _spy)
    real_check = reg.check_session_control
    checks: list[tuple[str, str | None]] = []

    def _spy_check(task_id, sid):
        checks.append((task_id, sid))
        return real_check(task_id, sid)

    monkeypatch.setattr(reg, "check_session_control", _spy_check)

    from ginno_runtime.tools.tasks import LOGS_NOT_OWNER

    for label, (logs, stop, remove, lister) in {
        "other session": (other_logs, other_stop, other_remove, other_list),
        "no session": (anon_logs, anon_stop, anon_remove, anon_list),
    }.items():
        assert stop(tid).startswith("[error]"), label
        assert remove(tid).startswith("[error]"), label
        for kwargs in ({}, {"tail": 5}, {"tail": 5, "full": True}, {"full": True},
                       {"snapshot": True}, {"since": "snap-nonexistent"},
                       {"tail": 5, "snapshot": True}):
            res = logs(tid, **kwargs)
            assert _text(res).startswith("[error]"), (label, kwargs)
            assert res[1] is None if isinstance(res, tuple) else True, (label, kwargs)
        # 无会话任务同样拒
        assert logs(sys_rec["id"], tail=5) == LOGS_NOT_OWNER, label
        assert logs(sys_rec["id"], full=True) == LOGS_NOT_OWNER, label
        # 列表是公共元数据：看得到任务行，但没有日志预览
        listing = lister()
        assert tid in listing and sys_rec["id"] in listing, label
        assert "SECRET-LOG-LINE" not in listing and "SYS-SECRET" not in listing, label

    assert stops == [] and removes == [], "越权控制必须零次到达 registry"
    # 日志门禁走发起会话判定，不借道控制门禁；受限调用零次触碰 spool 读函数
    assert checks == [(tid, "s-reso"), (tid, "s-reso"), (tid, None), (tid, None)]
    assert spool_reads == []
    live = reg.try_get(tid)
    assert live["status"] == "running" and live["origin_agent_id"] == "devo"
    assert task_store.read_index()[tid]["status"] == "running"
    assert reg.try_get(sys_rec["id"])["status"] == "running"

    # 源会话（授权方）控制仍可用
    assert owner_stop(tid).startswith(f"{tid}:")
    deadline = time.time() + 8
    while time.time() < deadline and reg.try_get(tid)["status"] == "running":
        reg._reap_once()  # 单测无事件循环：手动泵 reaper 收尾
        time.sleep(0.05)
    assert reg.try_get(tid)["status"] == "stopped"
    assert "removed" in owner_remove(tid)
    assert reg.try_get(tid) is None
    assert reg.try_get(sys_rec["id"])["status"] == "running"
    reg.stop(sys_rec["id"])
