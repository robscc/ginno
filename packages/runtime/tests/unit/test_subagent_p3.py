"""Unit tests for the subagent P3 runtime surface (shared contract items 1-5).

* type registry wiring (contract 1): agent_type hit → persona body prepended
  to the brief + toolset tightened by the type's fnmatch allow list + meta
  records agent_type; unknown type → [error] + the available list; no type →
  P2 behavior byte-for-byte (standard persona, no restriction);
* fork (contract 2): the child's initial history = freshly-id copies of the
  parent checkpoint messages + the standalone brief at the top; meta.subagent
  mode = "fork"; a fork child refuses fork=true; depth rules unchanged;
* concurrency setting (contract 3): subagent.max_concurrent read dynamically
  (settings write takes effect), GINNO_SUBAGENT_MAX overrides, clamped 1-16,
  and the cap replaces the P1 module constant in spawn + plan validation;
* soft warnings (contract 4): 80%-of-cap concurrency notice and the 500k
  cumulative subagent usage notice, each exactly once per session, Chinese
  copy with the current numbers;
* P2 leftovers (contract 5): the decompose command family runs OFF the
  receive loop (run_background_command) and cancel broadcasts
  ``subagent.plan.cancelled``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import jsonx as json
from ginno_runtime import paths, server_shared
from ginno_runtime import subagent_plan as plan_mod
from ginno_runtime import subagent_scheduler as sched
from ginno_runtime import subagent_types as st_mod
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.commands.registry import BuiltinCommand
from ginno_runtime.session_meta import _find_meta, _session_meta_upsert

pytestmark = pytest.mark.unit

SLUG = "default"


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _clean_state():
    regs = (
        server_shared._SESSION_CHILDREN,
        server_shared._STEER_STASH,
        server_shared._RUNNING_TURNS,
        server_shared._TURN_STOP,
        server_shared._TURN_TASKS,
        # Loop-bound locks: a finalize that reached the wake path binds one
        # per session id; leaving them behind would poison the scheduler
        # tests' fixed ids on the next event loop.
        server_shared._TURN_LOCKS,
        sched._FINALIZING,
        sched._WARNED_CONCURRENCY,
        plan_mod._PENDING_PLANS,
    )
    for r in regs:
        r.clear()
    yield
    for r in regs:
        r.clear()


@pytest.fixture(autouse=True)
def _fresh_spawn_lock():
    sched._SPAWN_LOCK = asyncio.Lock()
    yield


@pytest.fixture(autouse=True)
def _no_type_files():
    """The real ~/.ginno is isolated, but keep the registry deterministic
    anyway (a leftover subagents dir in a shared temp home would leak)."""
    st_mod._CACHE = None
    st_mod._DIR_STATE = None
    yield
    st_mod._CACHE = None
    st_mod._DIR_STATE = None


def _put_meta(meta: dict) -> None:
    paths.project_sessions_dir(SLUG).mkdir(parents=True, exist_ok=True)
    _session_meta_upsert(SLUG, meta)


def _main_meta(sid: str) -> dict:
    return {"id": sid, "title": f"t-{sid}", "created": time.time(), "updated": time.time()}


def _main_session(sid: str) -> dict:
    return {
        "session_id": sid,
        "project_slug": SLUG,
        "workspace": "/tmp",
        "agent_id": "dev",
        "model_provider": "custom",
        "model_name": None,
        "type": None,
        "context_folders": [],
        "primary_folder": None,
    }


def _sub_meta(
    sid: str, parent: str | None = None, depth: int = 0, status: str = "running",
    mode: str | None = None,
) -> dict:
    m: dict = {"id": sid, "title": f"t-{sid}", "created": time.time(), "updated": time.time()}
    if parent is not None:
        sa: dict = {
            "goal": "调研 OAuth 库", "constraints": "", "acceptance": "",
            "origin": "agent", "status": status, "result_summary": "",
        }
        if mode:
            sa["mode"] = mode
        m.update({
            "type": "subagent", "parent_session_id": parent,
            "depth": depth, "subagent": sa,
        })
    return m


def test_update_subagent_type_roundtrip_and_yaml_escaping(isolated_home):
    """产品内编辑（PUT /api/subagent_types 的内核）：写回→重载一致；空
    tools_allow 删除该键（= 不收紧）；含冒号/引号的描述不炸 YAML。"""
    _write_type("implementer", tools_allow="[read_file, bash]")
    t = st_mod.update_subagent_type(
        "implementer",
        description="实现: 含冒号与\"引号\"的描述",
        tools_allow=["mcp_*", "read_file", "bash"],
        model="prov_x/glm-5.3",
        body="你是实现型子代理。",
    )
    assert t is not None
    reloaded = st_mod.load_subagent_types(force=True)["implementer"]
    assert reloaded.tools_allow == ["mcp_*", "read_file", "bash"]
    assert reloaded.description == "实现: 含冒号与\"引号\"的描述"
    assert reloaded.model == "prov_x/glm-5.3"
    assert reloaded.body == "你是实现型子代理。"

    # 清空白名单 → 键整个删除 = 不收紧（子代继承全量并集，含 MCP）
    t2 = st_mod.update_subagent_type("implementer", tools_allow=[])
    assert t2 is not None and t2.tools_allow == []
    raw = (st_mod.subagents_dir() / "implementer.md").read_text(encoding="utf-8")
    assert "tools_allow" not in raw

    # 不存在的类型 / 非法名 → None（端点层转 unknown-type 错误）
    assert st_mod.update_subagent_type("nope") is None
    assert st_mod.update_subagent_type("../evil") is None


def _write_type(name: str, body: str = "你是只读调研员。", **fm) -> None:
    meta = {"name": name, "description": "只读调研类型", **fm}
    d = st_mod.subagents_dir()
    d.mkdir(parents=True, exist_ok=True)
    lines = ["---"] + [f"{k}: {v}" for k, v in meta.items()] + ["---", "", body, ""]
    (d / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    st_mod._CACHE = None
    st_mod._DIR_STATE = None


@pytest.fixture
def parent_session(monkeypatch, isolated_home) -> str:
    monkeypatch.setattr(
        "ginno_runtime.api.sessions.build_model", lambda *a, **k: object()
    )
    pid = "parent1"
    server_shared._SESSIONS[pid] = _main_session(pid)
    _put_meta(_main_meta(pid))
    return pid


@pytest.fixture
def radio(monkeypatch):
    state: dict = {"sent": [], "turns": [], "started": asyncio.Event()}

    async def fake_push(session_id, event, data, turn_id=None):
        state["sent"].append((session_id, event, data))

    async def fake_turn(session_id, text, extra_kwargs, stop_evt=None):
        state["turns"].append((session_id, text))
        state["started"].set()

    monkeypatch.setattr(sched, "_push_session_event", fake_push)
    monkeypatch.setattr(plan_mod, "_push_session_event", fake_push)
    monkeypatch.setattr(sched, "_run_managed_turn", fake_turn)
    return state


def _notices(state: dict) -> list[str]:
    return [d["message"] for _s, e, d in state["sent"] if e == "notice"]


def _seed_checkpoint(slug: str, sid: str, msgs: list) -> None:
    """A parent-side checkpoint the fork copies from (a full entry, exactly
    what one real turn leaves behind — shape-compatible with aget_tuple)."""
    cp = {
        "v": 1,
        "id": uuid.uuid4().hex,
        "ts": time.time(),
        "channel_values": {"messages": msgs},
        "channel_versions": {"messages": 1},
        "versions_seen": {},
    }
    FileCheckpointer(slug).put(
        {"configurable": {"thread_id": sid}}, cp, {"source": "input", "step": 0}, {}
    )


async def _child_messages(sid: str) -> list:
    tup = await FileCheckpointer(SLUG).aget_tuple({"configurable": {"thread_id": sid}})
    assert tup is not None
    return list(((tup.checkpoint.get("channel_values") or {}).get("messages")) or [])


# --------------------------------------------------------------------------- #
# contract 1: agent_type routing
# --------------------------------------------------------------------------- #
async def test_agent_type_hit_prepends_persona_and_tightens_tools(
    isolated_home, parent_session, radio
):
    _write_type("researcher", tools_allow="[read_file, glob_*]")
    res = await sched.create_subagent(
        parent_session, "调研三个库", agent_type="researcher"
    )
    assert res["ok"]
    await asyncio.sleep(0)
    child = res["session_id"]

    meta, _ = _find_meta(child)
    assert meta["subagent"]["agent_type"] == "researcher"
    assert meta["subagent"]["mode"] == "standard"
    # the brief turn carries the persona body BEFORE the envelope
    brief = radio["turns"][0][1]
    assert brief.index("你是只读调研员。") < brief.index("<ginno_subagent_brief>")
    # toolset tightened AT BUILD TIME: the bound roster only holds matches
    entry = server_shared._SESSIONS[child]
    assert entry["restrict_tools"] == ["read_file", "glob_*"]
    import fnmatch

    assert entry["all_tool_names"], "toolset must not be empty"
    for n in entry["all_tool_names"]:
        assert any(fnmatch.fnmatch(n, p) for p in ("read_file", "glob_*"))
    # the session survives a rebuild with the same restriction (meta-derived)
    server_shared._SESSIONS.pop(child)
    from ginno_runtime.api.sessions import _ensure_session

    rebuilt = _ensure_session(child)
    assert rebuilt["restrict_tools"] == ["read_file", "glob_*"]
    assert rebuilt["all_tool_names"] == entry["all_tool_names"]


async def test_agent_type_unknown_lists_available(isolated_home, parent_session, radio):
    _write_type("researcher")
    res = await sched.create_subagent(parent_session, "调研", agent_type="ghost")
    assert not res["ok"]
    assert res["error"].startswith("[error] Unknown subagent type")
    assert "researcher" in res["error"]  # the available list rides along
    assert radio["turns"] == []
    assert server_shared.subagent_children(parent_session) == []


async def test_spawn_rejects_missing_agent_type(isolated_home, parent_session, radio):
    res = await sched.create_subagent(parent_session, "普通委派")
    assert not res["ok"]
    assert "agent_type is required" in res["error"]
    await asyncio.sleep(0)
    assert "session_id" not in res
    assert radio["turns"] == []
    assert server_shared.subagent_children(parent_session) == []


async def test_agent_type_model_override(isolated_home, parent_session, radio):
    _write_type("big", model="custom/super-model")
    res = await sched.create_subagent(parent_session, "用指定模型", agent_type="big")
    child = res["session_id"]
    entry = server_shared._SESSIONS[child]
    assert entry["model_provider"] == "custom"
    assert entry["model_name"] == "super-model"
    meta, _ = _find_meta(child)
    assert meta["model"] == "super-model"


async def test_spawn_tool_fork_child_refuses_refork(isolated_home, monkeypatch, radio):
    """P3 contract 2: a fork child calling spawn_subagent(fork=true) gets the
    [error] from the TOOL layer (the scheduler enforces the same rule)."""
    monkeypatch.setattr(
        "ginno_runtime.api.sessions.build_model", lambda *a, **k: object()
    )
    _put_meta(_sub_meta("FK", parent="ROOT", depth=0, mode="fork"))
    _put_meta(_main_meta("ROOT"))
    server_shared._SESSIONS["FK"] = {**_main_session("FK"), "type": "subagent"}

    from ginno_runtime.tools.subagent import build_subagent_tools

    tools = {t.name: t for t in build_subagent_tools("FK", SLUG, subagent_depth=0)}
    out = await tools["spawn_subagent"].ainvoke({"goal": "再分一支", "agent_type": "implementer", "fork": True})
    assert out.startswith("[error]") and "fork" in out
    assert server_shared.subagent_children("FK") == []
    # The standard spawn schedules a turn. The radio fixture records it at
    # the runner boundary so the unit test cannot start a real wake at teardown.
    ok = await tools["spawn_subagent"].ainvoke({"goal": "标准委派", "agent_type": "implementer"})
    assert ok.startswith("subagent started")
    await asyncio.wait_for(radio["started"].wait(), timeout=2)
    children = server_shared.subagent_children("FK")
    assert len(children) == 1
    assert [sid for sid, _ in radio["turns"]] == children


# --------------------------------------------------------------------------- #
# contract 2: fork
# --------------------------------------------------------------------------- #
async def test_fork_copies_history_with_fresh_ids_and_brief_on_top(
    isolated_home, parent_session, radio
):
    parent_msgs = [
        HumanMessage(content="父问题一", id="h1"),
        AIMessage(
            content="父回答一",
            id="a1",
            tool_calls=[{"name": "read_file", "args": {"path": "x"}, "id": "tc1"}],
        ),
        ToolMessage(content="文件内容", tool_call_id="tc1", id="t1"),
        HumanMessage(content="父问题二", id="h2"),
        AIMessage(content="父结论", id="a2"),
    ]
    _seed_checkpoint(SLUG, parent_session, parent_msgs)

    res = await sched.create_subagent(
        parent_session, "并行分支任务", agent_type="implementer", fork=True
    )
    assert res["ok"]
    await asyncio.sleep(0)
    child = res["session_id"]

    meta, _ = _find_meta(child)
    assert meta["subagent"]["mode"] == "fork"

    msgs = await _child_messages(child)
    # brief first, then every copied message
    assert "并行分支" in str(msgs[0].content)
    assert "<ginno_subagent_brief>" in str(msgs[0].content)
    assert "(fork)" in str(msgs[0].content)  # lang-independent fork marker
    assert len(msgs) == len(parent_msgs) + 1
    for src, cp in zip(parent_msgs, msgs[1:]):
        assert cp.content == src.content
        assert cp.id != src.id  # every id freshly minted
    copied = [m.id for m in msgs]
    assert len(set(copied)) == len(copied)  # and unique among themselves
    # tool_calls / tool_call_id survive (the tool round-trips stay coherent)
    assert msgs[2].tool_calls == parent_msgs[1].tool_calls
    assert msgs[3].tool_call_id == "tc1"
    # the first turn is the fork start instruction, NOT a duplicate brief
    assert radio["turns"][0][1].startswith("This is a parallel branch (fork)")
    # SystemMessages are never carried over (the model layer adds its own)
    from langchain_core.messages import SystemMessage

    assert not any(isinstance(m, SystemMessage) for m in msgs)


async def test_fork_child_cannot_fork(isolated_home, parent_session, radio):
    res = await sched.create_subagent(parent_session, "第一代 fork", agent_type="implementer", fork=True)
    assert res["ok"]
    child = res["session_id"]
    res2 = await sched.create_subagent(child, "第二代 fork", agent_type="implementer", fork=True)
    assert not res2["ok"]
    assert "cannot fork again" in res2["error"]
    assert server_shared.subagent_children(child) == []


async def test_fork_does_not_change_depth_rules(isolated_home, parent_session, radio):
    res = await sched.create_subagent(parent_session, "fork 一层", agent_type="implementer", fork=True)
    assert res["ok"] and res["depth"] == 0
    child = res["session_id"]
    # depth rules are orthogonal: a fork child at depth 0 spawns at depth 1
    res2 = await sched.create_subagent(child, "标准子代", agent_type="implementer", fork=False)
    assert res2["ok"] and res2["depth"] == 1
    # and the structural depth cap still applies from a depth-2 session
    _put_meta(_sub_meta("D2K", parent="D2", depth=2))
    res3 = await sched.create_subagent("D2K", "越界 fork", agent_type="implementer", fork=True)
    assert not res3["ok"] and "Maximum nesting depth" in res3["error"]


async def test_fork_seed_failure_degrades_to_standard(
    isolated_home, parent_session, radio, monkeypatch
):
    async def boom(parent_id, child_id, slug, brief):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(sched, "_seed_fork_history", boom)
    res = await sched.create_subagent(parent_session, "fork 兜底", agent_type="implementer", fork=True)
    assert res["ok"]
    await asyncio.sleep(0)
    meta, _ = _find_meta(res["session_id"])
    assert meta["subagent"]["mode"] == "fork"  # still recorded as a fork
    # the brief ran as an ordinary first turn instead
    assert "<ginno_subagent_brief>" in radio["turns"][0][1]


# --------------------------------------------------------------------------- #
# contract 3: max_concurrent (settings + env, dynamic)
# --------------------------------------------------------------------------- #
def test_max_concurrent_default_and_settings(isolated_home, monkeypatch):
    monkeypatch.delenv("GINNO_SUBAGENT_MAX", raising=False)
    assert sched.max_concurrent() == 5
    p = paths.settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"subagent": {"max_concurrent": 3}}), encoding="utf-8")
    assert sched.max_concurrent() == 3  # dynamic: no restart needed
    p.write_text(json.dumps({"subagent": {"max_concurrent": 0}}), encoding="utf-8")
    assert sched.max_concurrent() == 1  # clamped
    p.write_text(json.dumps({"subagent": {"max_concurrent": 99}}), encoding="utf-8")
    assert sched.max_concurrent() == 16  # clamped
    p.write_text("{not json", encoding="utf-8")
    assert sched.max_concurrent() == 5  # unreadable settings → default


def test_max_concurrent_env_overrides_everything(isolated_home, monkeypatch):
    p = paths.settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"subagent": {"max_concurrent": 3}}), encoding="utf-8")
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "9")
    assert sched.max_concurrent() == 9
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "not-a-number")
    assert sched.max_concurrent() == 3  # bad env falls back to settings
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "200")
    assert sched.max_concurrent() == 16


async def test_spawn_cap_uses_live_setting(isolated_home, parent_session, radio, monkeypatch):
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "1")
    _put_meta(_sub_meta("busy1", parent="other", status="running"))
    res = await sched.create_subagent(parent_session, "第 2 个", agent_type="implementer")
    assert not res["ok"] and res.get("limit")
    assert "Concurrent subagent cap reached (1)" in res["error"]


async def test_plan_validation_uses_live_setting(isolated_home, monkeypatch):
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "2")
    subtasks, err = plan_mod.validate_subtasks(
        [{"agent_type": "implementer", "goal": f"g{i}", "reason": "r"} for i in range(3)]
    )
    assert subtasks is None and "cap (2)" in err
    subtasks, err = plan_mod.validate_subtasks(
        [{"agent_type": "implementer", "goal": f"g{i}", "reason": "r"} for i in range(2)]
    )
    assert subtasks is not None and err == ""


# --------------------------------------------------------------------------- #
# contract 4: soft warnings, once per session each
# --------------------------------------------------------------------------- #
async def test_concurrency_warning_at_80pct_once(isolated_home, parent_session, radio, monkeypatch):
    monkeypatch.setenv("GINNO_SUBAGENT_MAX", "10")  # floor = ceil(8) = 8
    for i in range(7):
        _put_meta(_sub_meta(f"wr{i}", parent="other", status="running"))
    res = await sched.create_subagent(parent_session, "第 8 个", agent_type="implementer")
    assert res["ok"]
    notices = _notices(radio)
    assert len(notices) == 1
    assert "8 subagents" in notices[0] and "10" in notices[0]
    # a second spawn past the floor does NOT re-warn (once per session)
    _put_meta(_sub_meta("wr7", parent="other", status="running"))
    res2 = await sched.create_subagent(parent_session, "第 9 个", agent_type="implementer")
    assert res2["ok"]
    assert len(_notices(radio)) == 1
    # a DIFFERENT owner session gets its own (single) warning at the same
    # floor (the two children spawned above count toward running too)
    server_shared._SESSIONS["parent2"] = _main_session("parent2")
    _put_meta(_main_meta("parent2"))
    assert await sched._maybe_warn_concurrency("parent2") is True
    notices = _notices(radio)
    assert len(notices) == 2
    assert "10 subagents" in notices[1]
    # ...and only once for that owner as well
    assert await sched._maybe_warn_concurrency("parent2") is False
    assert len(_notices(radio)) == 2


async def test_background_command_does_not_block_caller(monkeypatch, radio):
    """run_background_command = the WS branch's job: the handler (a decompose
    LLM call in production) runs while the CALLER keeps executing — the
    receive loop stays free for ping/stop/steer."""
    from ginno_runtime.commands import registry as cmd_reg

    assert "subagent" in plan_mod.BACKGROUND_ASYNC_COMMANDS
    assert "subagent-split" in plan_mod.BACKGROUND_ASYNC_COMMANDS

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_handler(project_slug=None, session=None, args=None):
        started.set()
        await release.wait()
        return "已生成拆分方案（2 个子任务）"

    original = cmd_reg.BUILTINS["subagent"]
    cmd_reg.BUILTINS["subagent"] = BuiltinCommand(
        name="subagent",
        description=original.description,
        handler=original.handler,
        async_handler=slow_handler,
    )
    try:
        session = _main_session("BG1")
        job = asyncio.create_task(
            plan_mod.run_background_command(session, "subagent", "拆分 任务", "t1")
        )
        await started.wait()
        assert not job.done()  # the caller was NOT blocked by the handler
        # ...and the loop can do other work meanwhile (the ping/stop guarantee)
        await asyncio.sleep(0)
        release.set()
        await job
    finally:
        cmd_reg.BUILTINS["subagent"] = original
    notices = _notices(radio)
    assert notices == ["已生成拆分方案（2 个子任务）"]


async def test_background_command_reports_handler_failure(monkeypatch, radio):
    from ginno_runtime.commands import registry as cmd_reg

    async def boom(project_slug=None, session=None, args=None):
        raise RuntimeError("模型网关超时")

    monkeypatch.setitem(
        cmd_reg.BUILTINS,
        "subagent-split",
        BuiltinCommand(name="subagent-split", description="", handler=None,
                       async_handler=boom),
    )
    await plan_mod.run_background_command(_main_session("BG2"), "subagent-split", "任务")
    notices = _notices(radio)
    assert notices and "subagent-split failed" in notices[-1]
    assert "模型网关超时" in notices[-1]


def _text_model(text: str) -> Any:
    class _M:
        async def ainvoke(self, messages):
            return AIMessage(content=text)

    return _M()


async def test_cancel_broadcasts_cancelled(isolated_home, monkeypatch, radio):
    monkeypatch.setattr(
        "ginno_runtime.models.build_model",
        lambda *a, **k: _text_model(
            json.dumps([{"agent_type": "implementer", "goal": "g1", "reason": "r1"}, {"agent_type": "implementer", "goal": "g2", "reason": "r2"}])
        ),
    )
    session = _main_session("CC1")
    await plan_mod.decompose_and_issue(session, "任务")  # issue a pending plan
    pending = plan_mod.get_pending_plan("CC1")
    assert pending is not None

    cancelled = await plan_mod.cancel_plan_and_broadcast("CC1", pending["plan_id"])
    assert cancelled is True
    assert plan_mod.get_pending_plan("CC1") is None
    ev = [d for _s, e, d in radio["sent"] if e == "subagent.plan.cancelled"]
    assert ev and ev[-1]["plan_id"] == pending["plan_id"]

    # idempotent end to end: an already-consumed id still broadcasts (every
    # tab's pending card must clear), but reports no-op
    cancelled2 = await plan_mod.cancel_plan_and_broadcast("CC1", pending["plan_id"])
    assert cancelled2 is False
    ev = [d for _s, e, d in radio["sent"] if e == "subagent.plan.cancelled"]
    assert len(ev) == 2


# --------------------------------------------------------------------------- #
# review fixes: fork tail heal + orphan reconciliation
# --------------------------------------------------------------------------- #
async def test_fork_heals_dangling_tool_call_tail(
    isolated_home, parent_session, radio
):
    """A fork runs from inside the parent's LIVE turn, so the checkpoint being
    copied ends with the AIMessage whose tool_calls (spawn_subagent's own,
    plus parallel batch mates) have no ToolMessage answers yet. Seeding that
    tail verbatim 400s every turn of the fork child (tool_use without
    tool_result) — the seed must append "(interrupted)" placeholders."""
    parent_msgs = [
        HumanMessage(content="父问题", id="h1"),
        AIMessage(content="父回答", id="a1"),
        AIMessage(
            content="",
            id="a2",
            tool_calls=[
                {"name": "spawn_subagent", "args": {"goal": "x"}, "id": "tcS"},
                {"name": "list_subagents", "args": {}, "id": "tcL"},
            ],
        ),
    ]
    _seed_checkpoint(SLUG, parent_session, parent_msgs)

    res = await sched.create_subagent(parent_session, "fork 任务", agent_type="implementer", fork=True)
    assert res["ok"]
    await asyncio.sleep(0)
    msgs = await _child_messages(res["session_id"])

    # the copied tail is complete: every tool_call id in the child history has
    # a following ToolMessage answer
    answers = {
        m.tool_call_id for m in msgs if isinstance(m, ToolMessage)
    }
    asked = {
        tc["id"]
        for m in msgs
        if isinstance(m, AIMessage)
        for tc in (getattr(m, "tool_calls", None) or [])
        if isinstance(tc, dict) and tc.get("id")
    }
    assert asked == {"tcS", "tcL"}  # batch copied faithfully
    assert asked <= answers  # and fully answered by placeholders
    tails = [m for m in msgs if isinstance(m, ToolMessage)][-2:]
    assert [t.tool_call_id for t in tails] == ["tcS", "tcL"]
    assert all(t.content == "(interrupted)" for t in tails)
    # placeholders carry fresh fork- ids (delta id discipline)
    assert all((t.id or "").startswith("fork-") for t in tails)

    # control: a clean parent tail gains NO placeholder
    _seed_checkpoint(
        SLUG,
        "parent-clean",
        [
            HumanMessage(content="q", id="c1"),
            AIMessage(
                content="a",
                id="c2",
                tool_calls=[{"name": "read_file", "args": {}, "id": "ctc"}],
            ),
            ToolMessage(content="body", tool_call_id="ctc", id="ct1"),
        ],
    )
    server_shared._SESSIONS["parent-clean"] = _main_session("parent-clean")
    _put_meta(_main_meta("parent-clean"))
    res2 = await sched.create_subagent("parent-clean", "干净尾巴", agent_type="implementer", fork=True)
    assert res2["ok"]
    await asyncio.sleep(0)
    msgs2 = await _child_messages(res2["session_id"])
    answers2 = {m.tool_call_id for m in msgs2 if isinstance(m, ToolMessage)}
    assert answers2 == {"ctc"}  # the real answer, no extra placeholder


def _put_sub_meta(sid, parent, depth, status, mode=None):
    _put_meta(_sub_meta(sid, parent=parent, depth=depth, status=status, mode=mode))


def test_reconcile_orphan_subagents_settles_live_metas(isolated_home):
    """Startup backstop: running/waiting metas stranded by the previous
    process are settled "stopped" (freeing concurrency slots); terminal metas
    are untouched; the concurrency count no longer sees the ghosts."""
    _put_meta(_main_meta("R1"))
    _put_sub_meta("R1A", "R1", 0, "running")
    _put_sub_meta("R1B", "R1", 0, "waiting")
    _put_sub_meta("R1C", "R1", 0, "done")
    _put_meta(_main_meta("R2"))
    _put_sub_meta("R2A", "R2", 0, "running")
    # a ghost under a stopped parent settles independently (no injection, so
    # tree order genuinely does not matter)
    _put_sub_meta("R1D", "R1", 1, "running")
    _put_sub_meta("R1E", "R1D", 2, "waiting")

    assert len(sched._running_subagent_metas()) == 3  # ghosts counted before
    settled = sched.reconcile_orphan_subagents()
    assert settled == 5
    for sid in ("R1A", "R1B", "R1D", "R1E"):
        found = _find_meta(sid)
        assert found and found[0]["subagent"]["status"] == "stopped"
    found = _find_meta("R1C")
    assert found and found[0]["subagent"]["status"] == "done"  # terminal kept
    assert sched._running_subagent_metas() == []  # cap freed
    # idempotent: a second pass has nothing to do
    assert sched.reconcile_orphan_subagents() == 0


@pytest.fixture
def exchange_chain(parent_session, radio, monkeypatch):
    from unittest.mock import AsyncMock

    from ginno_runtime.files.registry import reset_registries
    from ginno_runtime.plans import store, watcher
    from ginno_runtime.subagent_scheduler import exchange, gate
    from ginno_runtime.tools.plan_tools import build_plan_tools
    from ginno_runtime.tools.subagent import build_subagent_tools

    _write_type("writer", tools_allow="[read_file, write_file, edit_file, bash, mcp_*]")
    monkeypatch.setattr(store, "_CACHE", {})
    monkeypatch.setattr(exchange, "_ACTIVE", {})
    monkeypatch.setattr(watcher, "_PENDING_FLUSH", {})
    monkeypatch.setattr(watcher, "notify_change", lambda sid: None)
    monkeypatch.setattr("ginno_runtime.world_state.plan_confirm_agent_plans", lambda: False)
    monkeypatch.setattr(sched, "_inject_result", AsyncMock())
    monkeypatch.setattr(sched, "_final_report_text", AsyncMock(return_value="done"))
    monkeypatch.setattr(gate, "_gen_subagent_title", AsyncMock())
    root = paths.session_files_dir(SLUG, parent_session)
    root.mkdir(parents=True, exist_ok=True)
    (root / "source").write_text("original")
    (root / "other").write_text("private")
    tools = build_subagent_tools(parent_session, SLUG) + build_plan_tools(parent_session, SLUG)
    reset_registries()
    yield root, {t.name: t for t in tools}
    reset_registries()


async def test_standalone_exchange(exchange_chain, parent_session, radio):
    from pathlib import Path

    from ginno_runtime.artifacts.store import list_artifacts
    from ginno_runtime.files import get_registry
    from ginno_runtime.tools.builtin import build_builtin_tools

    root, tools = exchange_chain
    args = dict(goal="write", agent_type="writer", input_files=["source"], expected_outputs=[{"path": "doc"}])
    spawn = tools["spawn_subagent"]
    assert "[error]" in await spawn.ainvoke({**args, "peer": "remote"})
    assert "[error]" in await spawn.ainvoke({**args, "input_files": ["../other"]})
    result = await spawn.ainvoke(args)
    assert "session_id=" in result, result
    await asyncio.sleep(0)
    child, brief = radio["turns"][0]
    entry = server_shared._SESSIONS[child]
    assert set(entry["all_tool_names"]) == {"read_file", "write_file", "edit_file"}
    assert not entry["context_dirs"]
    assert st_mod.restrict_for_meta(_find_meta(child)[0]) == entry["restrict_tools"]
    ws = Path(entry["workspace"])
    attempt, = (ws / "exchange").iterdir()
    source = attempt / "inputs/source"
    output = attempt / "outputs/doc"
    assert str(source) in brief and str(output) in brief and str(root) not in brief
    bound = {t.name: t for t in build_builtin_tools(str(ws), session_id=child)}
    for p in (root / "source", root / "other", root.parent.parent.parent / "outside"):
        assert "[error]" in bound["read_file"].invoke({"path": str(p)})
    for p in (root / "source", source):
        assert "[error]" in bound["write_file"].invoke({"path": str(p), "content": "changed"})
        assert p.read_text() == "original"
    assert "[error]" in bound["edit_file"].invoke({"path": str(source), "old": "original", "new": "bad"})
    assert "original" in bound["read_file"].invoke({"path": str(source)})
    bound["write_file"].invoke({"path": str(output), "content": "result"})
    await sched.on_turn_settled(child)
    sa = _find_meta(child)[0]["subagent"]
    assert sa["status"] == "done", sa
    # Rebuild from persisted identity after the live attempt is gone.
    write = next(t for t in build_builtin_tools(str(ws), session_id=child) if t.name == "write_file")
    assert "read-only" in write.invoke({"path": str(source), "content": "changed"})
    assert source.read_text() == "original"
    other = ws / "exchange" / uuid.uuid4().hex / "inputs/source"
    write.invoke({"path": str(other), "content": "ok"})
    assert other.read_text() == "ok"
    plain = root / "exchange" / attempt.name / "inputs/source"
    write = next(t for t in build_builtin_tools(str(root), session_id=parent_session) if t.name == "write_file")
    write.invoke({"path": str(plain), "content": "ok"})
    assert plain.read_text() == "ok"
    row, = sa["delivery"]["files"]
    assert Path(row["ref"]).is_relative_to(root) and Path(row["ref"]).read_text() == "result"
    assert list_artifacts(SLUG, parent_session)[0]["id"] == row["artifact_id"]
    assert get_registry(SLUG).get(row["file_id"])["session_id"] == parent_session
    assert row["ref"] in sched._inject_result.await_args.args[1]
    assert row["ref"] in await tools["list_subagents"].ainvoke({"wait": True})
    assert any(d.get("delivery") == sa["delivery"] for _, ev, d in radio["sent"] if ev == "subagent.status")


@pytest.mark.parametrize("mode", ["success", "tamper", "cancel", "restart"])
async def test_exchange_plan_chain(exchange_chain, parent_session, mode):
    from pathlib import Path

    from ginno_runtime.plans import store, watcher
    from ginno_runtime.subagent_scheduler import exchange, task_recovery

    root, tools = exchange_chain
    base = {"agent_type": "writer", "goal": "build"}
    first = {**base, "input_files": ["source"], "expected_outputs": [{"path": "report"}]}
    second = {**base, "depends_on": ["it_1"]}
    create = tools["create_subagent_plan"]
    assert "[error]" in await create.ainvoke({"title": "invalid", "items": [{**first, "backend": "pi"}]})
    result = await create.ainvoke({"title": "chain", "items": [first, second]})
    assert "[plan created]" in result, result
    pid = store.list_plans(SLUG, parent_session)[0]["plan_id"]

    def read():
        return store.get_plan(SLUG, parent_session, pid)

    async def tick():
        await watcher._reconcile(SLUG, parent_session, read())
        await asyncio.sleep(0)
        return read()["items"]

    async def retry(iid):
        update = {iid: {"expected_outputs": [{"path": "final"}]}} if iid == "it_2" else {}
        result = await tools["amend_plan"].ainvoke({"plan_id": pid, "reset_items": [iid], "update_items": update})
        assert "[plan amended]" in result, result
        return await tick()

    store._CACHE.clear()
    a, b = await tick()
    assert a["status"] == "running" and b["status"] == "pending", a
    old = exchange._ACTIVE[a["child_session_id"]]
    assert (old.input_dir / "source").read_text() == "original"
    await sched.on_turn_settled(old.child_session_id)
    a, b = await tick()
    assert a["status"] == "failed" and "report" in a["error"] and not a.get("delivery")
    assert b["status"] == "pending"
    (old.output_dir / "report").write_text("stale")
    a, _ = await retry("it_1")
    current = exchange._ACTIVE[a["child_session_id"]]
    assert current.child != old.child and current.attempt_id != old.attempt_id
    (current.output_dir / "report").write_text("fresh")
    (current.output_dir / "extra").write_text("ignored")
    if mode == "cancel":
        store.cancel_plan(SLUG, parent_session, pid)
    if mode == "restart":
        server_shared._TURN_STOP.clear()
        exchange._ACTIVE.clear()
        meta = _find_meta(current.child_session_id)[0]
        assert not task_recovery.prepare_tree(SLUG, [meta])
        sched.reconcile_orphan_subagents()
        assert sched.subagent_recovery_blocked(current.child_session_id)
    await sched.on_turn_settled(current.child_session_id)
    if mode in ("restart", "cancel"):
        assert not current.destination.exists()
        assert _find_meta(current.child_session_id)[0]["subagent"]["status"] == "stopped"
        return
    if mode == "tamper":
        published = current.destination / "files/report"
        published.chmod(0o600)
        published.write_text("tampered")
    store._CACHE.clear()
    a, b = await tick()
    assert a["status"] == "done" and a["delivery"]["attempt_id"] == current.attempt_id, a
    if mode == "tamper":
        assert b["status"] == "failed" and not b["child_session_id"], b
        return
    assert b["status"] == "running", b
    downstream = exchange._ACTIVE[b["child_session_id"]]
    assert list(downstream.input_dir.iterdir()) == [downstream.input_dir / "report"]
    assert (downstream.input_dir / "report").read_text() == "fresh"
    # The successor had no explicit file fields. Use a failed turn to retry
    # it with a new output contract, then require the newly declared file.
    await sched.on_turn_settled(downstream.child_session_id, turn_failed=True)
    _, b = await tick()
    assert read()["status"] == "completed" and b["status"] == "failed"
    _, b = await retry("it_2")
    last = exchange._ACTIVE[b["child_session_id"]]
    (last.output_dir / "final").write_text("accepted")
    await sched.on_turn_settled(last.child_session_id)
    _, b = await tick()
    assert b["status"] == "done" and Path(b["delivery"]["manifest_path"]).is_relative_to(root)


async def test_exchange_registration_failure(exchange_chain, parent_session, radio, monkeypatch):
    from ginno_runtime.artifacts.store import list_artifacts
    from ginno_runtime.files import get_registry
    from ginno_runtime.subagent_scheduler import exchange

    _, tools = exchange_chain
    await tools["spawn_subagent"].ainvoke(dict(goal="write", agent_type="writer", input_files=[]))
    await asyncio.sleep(0)
    child, _ = radio["turns"][0]
    attempt = exchange._ACTIVE[child]
    for name in ("first", "second"):
        (attempt.output_dir / name).write_text("ok")
    registry = get_registry(SLUG)
    register = registry.register

    def reject(name, *args, **kwargs):
        if name == "second":
            raise OSError("disk full")
        return register(name, *args, **kwargs)

    monkeypatch.setattr(registry, "register", reject)
    await sched.on_turn_settled(child)
    sa = _find_meta(child)[0]["subagent"]
    assert sa["status"] == "failed" and "disk full" in sa["error"] and not sa.get("delivery")
    assert not list_artifacts(SLUG, parent_session) and not registry.list_session(parent_session)
    assert not attempt.destination.exists()


async def test_exchange_direct_edges_only(exchange_chain, parent_session):
    from ginno_runtime.plans import store, watcher
    from ginno_runtime.subagent_scheduler import exchange

    _, tools = exchange_chain
    base = dict(goal="build", agent_type="writer")
    items = [
        {**base, "expected_outputs": [{"path": name}]} for name in ("first", "sibling")
    ] + [
        {**base, "depends_on": ["it_1"], "expected_outputs": [{"path": "middle"}]},
        {**base, "depends_on": ["it_3"]},
    ]
    await tools["create_subagent_plan"].ainvoke({"title": "edges", "items": items})
    plan, = store.list_plans(SLUG, parent_session)

    async def tick():
        current = store.get_plan(SLUG, parent_session, plan["plan_id"])
        await watcher._reconcile(SLUG, parent_session, current)
        return [exchange._ACTIVE[x["child_session_id"]] for x in store.running_items(current)]

    first, sibling = await tick()
    for attempt, name in [(first, "first"), (sibling, "sibling")]:
        (attempt.output_dir / name).write_text(name)
        await sched.on_turn_settled(attempt.child_session_id)
    middle, = await tick()
    assert [p.name for p in middle.input_dir.iterdir()] == ["first"]
    (middle.output_dir / "middle").write_text("middle")
    await sched.on_turn_settled(middle.child_session_id)
    end, = await tick()
    assert [p.name for p in end.input_dir.iterdir()] == ["middle"]
    await sched.on_turn_stopped(end.child_session_id)


@pytest.mark.parametrize("action", ["retry", "invalidate"])
async def test_exchange_empty_chain(exchange_chain, parent_session, action, monkeypatch):
    from ginno_runtime.plans import store, watcher
    from ginno_runtime.subagent_scheduler import exchange

    _, tools = exchange_chain
    base = dict(goal="build", agent_type="writer")
    items = [{**base, "expected_outputs": []}, {**base, "depends_on": ["it_1"]},
             {**base, "depends_on": ["it_2"]}]
    await tools["create_subagent_plan"].ainvoke({"title": "empty", "items": items})
    plan, = store.list_plans(SLUG, parent_session)
    args = SLUG, parent_session, plan["plan_id"]

    async def tick():
        await watcher._reconcile(SLUG, parent_session, store.get_plan(*args))
        await asyncio.sleep(0)
        return store.get_plan(*args)["items"]

    first, _, _ = await tick()
    await sched.on_turn_settled(first["child_session_id"])
    first, second, _ = await tick()
    assert first["delivery"]["files"] == []
    middle = exchange._ACTIVE[second["child_session_id"]]
    assert middle.output_dir.is_dir() and not list(middle.input_dir.iterdir())
    assert set(server_shared._SESSIONS[middle.child_session_id]["all_tool_names"]) == {
        "read_file", "write_file", "edit_file"
    }
    (middle.output_dir / "middle").write_text("old")
    if action == "invalidate":
        collect = exchange.ex.collect

        def invalidate(*params, **kwargs):
            receipt = collect(*params, **kwargs)
            assert receipt.manifest_path.exists()
            first["delivery"]["attempt_id"] = "changed"
            return receipt

        monkeypatch.setattr(exchange.ex, "collect", invalidate)
        await sched.on_turn_settled(middle.child_session_id)
        assert _find_meta(middle.child_session_id)[0]["subagent"]["status"] == "stopped"
        assert not middle.destination.exists()
        return
    await sched.on_turn_settled(middle.child_session_id)
    _, _, third = await tick()
    last = exchange._ACTIVE[third["child_session_id"]]
    assert (last.input_dir / "middle").read_text() == "old"
    key = (*args, "it_3")
    store.LAUNCHING_ITEMS.add(key)
    try:
        assert "launching" in store.amend_plan(*args, reset=["it_1"])[1]
    finally:
        store.LAUNCHING_ITEMS.remove(key)
    assert "it_3 is running" in store.amend_plan(*args, reset=["it_1"])[1]
    await sched.on_turn_settled(last.child_session_id)
    before = await tick()
    updated, error = store.amend_plan(*args, reset=["it_1"])
    assert not error and updated["status"] == store.PLAN_ACTIVE
    for old, row in zip(before, updated["items"], strict=True):
        assert row["status"] == "pending" and row["attempts"] == old["attempts"] + 1
        assert not row["child_session_id"] and "delivery" not in row
    first, _, _ = await tick()
    await sched.on_turn_settled(first["child_session_id"])
    _, second, _ = await tick()
    fresh = exchange._ACTIVE[second["child_session_id"]]
    (fresh.output_dir / "middle").write_text("new")
    await sched.on_turn_settled(fresh.child_session_id)
    _, _, third = await tick()
    final = exchange._ACTIVE[third["child_session_id"]]
    assert (final.input_dir / "middle").read_text() == "new"
    await sched.on_turn_settled(final.child_session_id)


@pytest.mark.parametrize("stop", ["cancel", "task"])
async def test_exchange_cancel_during_collection(exchange_chain, parent_session, monkeypatch, stop):
    import threading

    from ginno_runtime.artifacts.store import list_artifacts
    from ginno_runtime.subagent_scheduler import exchange

    _, tools = exchange_chain
    await tools["spawn_subagent"].ainvoke(dict(goal="write", agent_type="writer", input_files=[]))
    attempt, = exchange._ACTIVE.values()
    child = attempt.child_session_id
    (attempt.output_dir / "doc").write_text("partial")
    collect = exchange.ex.collect
    ready, resume = threading.Event(), threading.Event()

    def pause(*args, **kwargs):
        delivery = collect(*args, **kwargs)
        ready.set()
        assert resume.wait(5)
        return delivery

    monkeypatch.setattr(exchange.ex, "collect", pause)
    task = asyncio.create_task(exchange.finish(SLUG, parent_session, child, attempt.attempt_id, "done"))
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        assert (attempt.destination / "manifest.json").exists()
        if stop == "task":
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        else:
            exchange.cancel(child)
    finally:
        resume.set()
    if stop == "task":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task == ("stopped", None)
    assert not attempt.destination.exists()
    assert not list_artifacts(SLUG, parent_session)


def test_exchange_receipt_path_explicit_session_id_validation(isolated_home):
    """回执文件名显式校验：允许 ASCII 字母/数字/_/-（不再隐含要求全 hex），
    拒绝空串、点、路径分隔符、空白、非 ASCII 与超长 id。"""
    from ginno_runtime import subagent_exchange as exmod
    from ginno_runtime.subagent_scheduler import exchange

    base = paths.home() / "subagent-deliveries"
    hex_id = "abcdef0123456789abcdef0123456789"
    assert exchange._receipt_path(hex_id) == base / f"{hex_id}.json"
    assert exchange._receipt_path("sess-01_A") == base / "sess-01_A.json"
    for bad in ("", "a/b", "../x", ".", "..", "a.b", "a b", "会话", "x" * 129):
        with pytest.raises(exmod.ExchangeError, match="Invalid delivery session"):
            exchange._receipt_path(bad)
