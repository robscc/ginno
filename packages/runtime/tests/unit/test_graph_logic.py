"""Unit tests for pure graph helpers + one real-graph drive with the fake LLM."""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage
from langgraph.graph import END

from ginno_runtime import paths
from ginno_runtime.agents.registry import AgentConfig
from ginno_runtime.graph import (
    _allowed_tool_names,
    build_agent_system_prompt,
    route_after_agent,
    tool_allowed,
)
from ginno_runtime.testing.fake_model import ScriptedChatModel, script
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.render_tools import attach_ref, render_widget

pytestmark = pytest.mark.unit


def _agent(allow):
    return AgentConfig(id="t", name="T", system_prompt="You are T.", tools_allow=allow)


def test_tool_allowed_no_agent_allows_all():
    assert tool_allowed(None, "anything") is True


def test_tool_allowed_wildcard():
    assert tool_allowed(_agent(["*"]), "bash") is True


def test_tool_allowed_fnmatch():
    a = _agent(["read_*"])
    assert tool_allowed(a, "read_file") is True
    assert tool_allowed(a, "write_file") is False


def test_structured_tools_always_allowed():
    a = _agent(["read_file"])  # narrow allowlist
    assert tool_allowed(a, "render_widget") is True
    assert tool_allowed(a, "attach_ref") is True


def test_ask_user_available_to_every_role():
    """An agent that cannot ask is an agent that guesses — and this tool grants
    no capability, so a narrow allowlist must not lock it out. Note the
    deliberate contrast with install_skills, which stays gated."""
    a = _agent(["read_file"])
    assert tool_allowed(a, "ask_user") is True
    assert tool_allowed(a, "install_skills") is False
    assert tool_allowed(a, "workflow_run") is True
    assert tool_allowed(a, "workflow_get") is True
    assert tool_allowed(a, "artifact_register") is True
    assert tool_allowed(a, "use_skill") is True
    # management stays gated — a read-only analyst must not rewrite skills
    assert tool_allowed(a, "install_skills") is False
    assert tool_allowed(a, "uninstall_skill") is False


def test_skill_extra_allow_widens_after_activation(isolated_home):
    """Analyst + aliyun-bill: use_skill is always visible; bash only after
    the skill is on active_skills (script skills default to bash)."""
    from ginno_runtime.graph import _skill_extra_allow

    d = isolated_home / "skills" / "aliyun-bill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: aliyun-bill\ndescription: bills\ntrigger: both\n---\n\n"
        "跑 python3 aliyun_bill.py $ARGUMENTS\n",
        encoding="utf-8",
    )
    a = _agent(["read_file", "glob_files"])
    assert tool_allowed(a, "use_skill") is True
    assert tool_allowed(a, "bash") is False
    extra = _skill_extra_allow({"active_skills": ["aliyun-bill"], "project_slug": "default"})
    assert "bash" in extra
    # P05-04 权限取交集：只读角色（read_file/glob_files）激活技能后 bash 仍不可用
    # ——技能的 tools: 是请求不是授权，撤销/未授予的权限不因激活而恢复。
    assert tool_allowed(a, "bash", extra) is False
    assert tool_allowed(a, "bash") is False
    # 对照：角色本身允许 bash → 技能激活后照常绑定（同一 extra，证明不是空转）
    assert tool_allowed(_agent(["read_file", "bash"]), "bash", extra) is True
    t = isolated_home / "skills" / "bills-like"
    t.mkdir(parents=True)
    (t / "SKILL.md").write_text(
        "---\nname: bills-like\ndescription: t\ntrigger: both\n"
        "tools: [aliyun_bill_list]\n---\n\nlist\n",
        encoding="utf-8",
    )
    extra2 = _skill_extra_allow({"active_skills": ["bills-like"], "project_slug": "default"})
    assert extra2 == ["aliyun_bill_list"]
    assert "bash" not in extra2


# ------------------- lazy tool families (skill ladder) ------------------- #
def test_browser_tools_lazily_gated():
    """The lazily-gated family (browser_*) never pre-binds via tools_allow
    (even "*") — its schema tokens ride a session only after use_skill
    activated the family's sticky skill."""
    a = _agent(["*"])
    assert tool_allowed(a, "browser_computer") is False
    # activation surface: the pattern lands in extra via the skill ladder
    assert tool_allowed(a, "browser_computer", ["browser_*"]) is True


def test_sticky_channel_widens_extra(isolated_home):
    from ginno_runtime.graph import _skill_extra_allow

    # active_skills is empty (reset by the WS layer each turn) yet the sticky
    # session channel keeps the toolsets bound after the first activation
    extra = _skill_extra_allow({"active_skills": [], "sticky_skills": ["browser"]})
    assert "browser_*" in extra
    # a second sticky skill (user-installed) widens the same channel
    d = isolated_home / "skills" / "notes"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: notes\ndescription: n\ntrigger: both\ntools: [notes_list]\n"
        "sticky: true\n---\n\nbody\n",
        encoding="utf-8",
    )
    state = {"active_skills": [], "sticky_skills": ["browser", "notes"], "project_slug": "default"}
    extra = _skill_extra_allow(state)
    assert "browser_*" in extra and "notes_list" in extra
    # and it merges with live skills
    extra = _skill_extra_allow({"active_skills": ["browser"], "sticky_skills": ["notes"],
                                "project_slug": "default"})
    assert "browser_*" in extra and "notes_list" in extra


async def test_use_skill_browser_sets_sticky_channel(isolated_home):
    """use_skill("browser") lands the sticky skill on the session-persistent
    append-only channel (the builtin skill ships with the package)."""
    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import script_tool_call
    from ginno_runtime.tools.skill_tools import build_skill_tools

    model = ScriptedChatModel(
        scripts=[
            script(tool_calls=[script_tool_call("use_skill", {"name": "browser", "request": "open example.com"})]),
            script(text="browser skill loaded"),
        ]
    )
    graph = build_graph(
        model=model,
        project_slug="default",
        workspace="/tmp",
        mcp_tools=[],
        all_tools=build_skill_tools("default"),
    )
    cfg = {"configurable": {"thread_id": "t-browser", "project_slug": "default", "agent_id": "dev"}}
    result = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="打开 example.com")],
            "workspace": "/tmp",
            "project_slug": "default",
            "agent_id": "dev",
            "active_skills": [],
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    assert result.get("sticky_skills") == ["browser"]
    assert "browser" in (result.get("active_skills") or [])
    # next turn: WS input_state sends sticky_skills=[] (append-only reducer →
    # no-op) and active_skills=[] (per-turn reset); the sticky value survives
    model2 = ScriptedChatModel(scripts=[script(text="still active")])
    graph2 = build_graph(
        model=model2, project_slug="default", workspace="/tmp", mcp_tools=[],
        all_tools=build_skill_tools("default"),
    )
    result2 = await graph2.ainvoke(
        {
            "messages": [HumanMessage(content="继续")],
            "workspace": "/tmp",
            "project_slug": "default",
            "agent_id": "dev",
            "active_skills": [],
            "sticky_skills": [],  # reducer no-op — value survives
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    assert result2.get("sticky_skills") == ["browser"]


async def test_use_skill_activates_skill_on_state(isolated_home):
    """After use_skill succeeds, active_skills carries the name so the next
    agent step can bind the skill's declared (or default bash) tools."""
    from langchain_core.messages import ToolMessage

    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import script_tool_call
    from ginno_runtime.tools.skill_tools import build_skill_tools

    d = isolated_home / "skills" / "aliyun-bill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: aliyun-bill\ndescription: bills\ntrigger: both\n---\n\n"
        "跑 python3 aliyun_bill.py $ARGUMENTS\n",
        encoding="utf-8",
    )
    model = ScriptedChatModel(
        scripts=[
            script(tool_calls=[script_tool_call("use_skill", {"name": "aliyun-bill", "request": "overview"})]),
            script(text="ok, following the skill"),
        ]
    )
    graph = build_graph(
        model=model,
        project_slug="default",
        workspace="/tmp",
        mcp_tools=[],
        all_tools=build_skill_tools("default"),
    )
    cfg = {"configurable": {"thread_id": "t-skill", "project_slug": "default", "agent_id": "dev"}}
    result = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="拉一下百炼账单")],
            "workspace": "/tmp",
            "project_slug": "default",
            "agent_id": "dev",
            "active_skills": [],
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    assert "aliyun-bill" in (result.get("active_skills") or [])
    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert tool_msgs and '<skill name="aliyun-bill">' in tool_msgs[0].content
    assert "overview" in tool_msgs[0].content


def test_allowed_tool_names_filters():
    tools = build_builtin_tools() + [render_widget, attach_ref]
    names = _allowed_tool_names(_agent(["read_file", "render_widget"]), tools)
    assert "read_file" in names
    assert "render_widget" in names
    assert "write_file" not in names


def test_route_after_agent():
    assert route_after_agent({"pending_tool_calls": [{"name": "x"}]}) == "permission"
    assert route_after_agent({"pending_tool_calls": []}) == END


def test_system_prompt_contains_persona_and_tools(isolated_home):
    tools = build_builtin_tools() + [render_widget, attach_ref]
    prompt = build_agent_system_prompt(_agent(["*"]), "p", tools)
    assert "You are T." in prompt
    assert "operating in this turn as **T**" in prompt
    assert "Tools available to you in this role" in prompt


def test_system_prompt_lists_no_tools_when_narrow(isolated_home):
    prompt = build_agent_system_prompt(_agent([]), "p", [])
    assert "(none" in prompt


async def test_graph_drives_no_tool_reply(isolated_home):
    paths.ensure_layout()
    from ginno_runtime.graph import build_graph

    model = ScriptedChatModel(scripts=[script(text="hi back")])
    graph = build_graph(model=model, project_slug="p", workspace="/tmp", mcp_tools=[])
    cfg = {"configurable": {"thread_id": "t", "project_slug": "p", "agent_id": "dev"}}
    result = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="hi")],
            "workspace": "/tmp",
            "project_slug": "p",
            "agent_id": "dev",
            "active_skills": [],
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    assert result["messages"][-1].content == "hi back"


def test_system_prompt_carries_workspace_and_skill_dirs(isolated_home):
    """F1/A1+A6 unfreeze: the stable layer must tell the model where it is
    and where skills live (2026-08 skill-install incident)."""
    from ginno_runtime.graph import build_stable_system

    ws_dir = str(paths.home() / "projects" / "p" / "sessions" / "s1")
    prompt = build_stable_system(
        _agent(["*"]), "p", build_builtin_tools(ws_dir), workspace=ws_dir
    )
    assert f"<workspace>{ws_dir}" in prompt
    assert str(paths.global_skills_dir()) in prompt
    assert "install_skills" in prompt  # guidance present for a ["*"] agent


def test_stable_system_instructs_artifact_registration_when_attach_ref_allowed(isolated_home):
    """Files written via bash/python heredocs are opaque to the Artifacts
    panel; the stable layer must tell the model to echo them through
    attach_ref (2026-08-17 turn 4b5a390f produced files that never showed
    up). Gated on attach_ref so agents without it don't get dead guidance."""
    from ginno_runtime.graph import build_stable_system
    from ginno_runtime.tools.render_tools import attach_ref, render_widget

    ws_dir = str(paths.home() / "projects" / "p" / "sessions" / "s2")
    # mirror the production assembly (graph.py: builtin + [render_widget, attach_ref])
    tools = build_builtin_tools(ws_dir) + [render_widget, attach_ref]
    assert any(t.name == "attach_ref" for t in tools)  # sanity: it's builtin

    prompt = build_stable_system(_agent(["*"]), "p", tools, workspace=ws_dir)
    assert "Artifact registration" in prompt
    assert "attach_ref(kind='file'" in prompt
    assert "write_file outputs" in prompt  # echo rule covers write_file too

    # gating: without attach_ref in the allowed set, no dead guidance
    no_attach = [t for t in tools if t.name != "attach_ref"]
    prompt2 = build_stable_system(_agent(["*"]), "p", no_attach, workspace=ws_dir)
    assert "Artifact registration" not in prompt2


async def test_permission_block_does_not_fork_lanes(isolated_home):
    """2026-11-03 regression (session 1a0c1d77): langgraph 1.2.x fires a
    node's static edges IN ADDITION to a returned Command's goto. With a
    static permission→tools edge, a hook block (Command goto="agent") also
    scheduled tools, forking two concurrent task lanes — a shadow agent
    re-sampled before tools committed (orphaning the previous round's
    tool_calls → spinner bubbles) and tools ran twice per round (bg_run
    spawned duplicate tasks). Permission must route via Command alone."""
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.tools import tool

    from ginno_runtime.graph import build_graph
    from ginno_runtime.hooks.dispatcher import HookResult
    from ginno_runtime.testing.fake_model import script_tool_call

    executions: list[str] = []

    @tool
    def counter(step: str) -> str:
        """Non-idempotent side-effect detector: records each execution."""
        executions.append(step)
        return f"ok {step}"

    class BlockFirstHook:
        """PreToolUse hook that blocks exactly the first call, like the
        rm -rf literal hook did at 05:50:06 in the incident session."""

        def __init__(self):
            self.fired = 0

        async def dispatch(self, event, matcher=None, *, plugin_hooks=True):
            self.fired += 1
            if self.fired == 1:
                return [HookResult(block=True, reason="literal denied")]
            return []

    model = ScriptedChatModel(
        scripts=[
            script(tool_calls=[script_tool_call("counter", {"step": "r1"})]),
            script(tool_calls=[script_tool_call("counter", {"step": "r2"})]),
            script(text="done"),
        ]
    )
    graph = build_graph(
        model=model,
        project_slug="p",
        workspace="/tmp",
        mcp_tools=[],
        all_tools=[counter],
        hook_dispatcher=BlockFirstHook(),
    )
    cfg = {"configurable": {"thread_id": "t-block", "project_slug": "p", "agent_id": "dev"}}
    result = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="go")],
            "workspace": "/tmp",
            "project_slug": "p",
            "agent_id": "dev",
            "active_skills": [],
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    msgs = result["messages"]
    # turn completed on the scripted final text
    assert msgs[-1].content == "done"
    # the blocked round never executed; the re-issued round executed EXACTLY
    # once — no shadow lane double-running tools
    assert executions == ["r2"]
    # 2026-11-08 (PR #55): blocked/deny 现在补配对 ToolMessage(status=
    # error) —— 断言从旧设计的「r1 例外（由 AIMessage block notice 回答）」
    # 反转为更强不变量：**每个** tool_call（含被拦截的 r1）都有配对的
    # ToolMessage 响应，无悬挂调用；r1 的响应内容即拦截通知。
    answered = {m.tool_call_id for m in msgs if isinstance(m, ToolMessage)}
    r1_ids = [
        tc["id"]
        for m in msgs
        if isinstance(m, AIMessage)
        for tc in (m.tool_calls or [])
        if isinstance(tc, dict) and tc.get("args", {}).get("step") == "r1"
    ]
    all_ids = {
        tc["id"]
        for m in msgs
        if isinstance(m, AIMessage)
        for tc in (m.tool_calls or [])
        if isinstance(tc, dict)
    }
    assert all_ids <= answered
    r1_answers = [
        m for m in msgs
        if isinstance(m, ToolMessage) and m.tool_call_id in set(r1_ids)
    ]
    assert r1_answers
    assert all("[blocked:" in (m.content or "") and m.status == "error" for m in r1_answers)


async def test_raising_tool_is_contained_not_fatal(isolated_home):
    """The 2026-08 incident shape: a tool raises OSError mid-call. The turn
    must survive — the exception becomes an error ToolMessage the agent reads,
    not a 500 that kills the conversation."""
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import tool

    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import script_tool_call

    @tool
    def boom(x: str) -> str:
        """Always raises — like the old glob_files on a bad path."""
        raise OSError(22, "Invalid argument", "/.resolve/skills")

    model = ScriptedChatModel(
        scripts=[
            script(tool_calls=[script_tool_call("boom", {"x": "1"})]),
            script(text="recovered"),
        ]
    )
    graph = build_graph(
        model=model, project_slug="p", workspace="/tmp", mcp_tools=[], all_tools=[boom]
    )
    cfg = {"configurable": {"thread_id": "t2", "project_slug": "p", "agent_id": "dev"}}
    result = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="do it")],
            "workspace": "/tmp",
            "project_slug": "p",
            "agent_id": "dev",
            "active_skills": [],
            "pending_tool_calls": [],
        },
        config=cfg,
    )
    msgs = result["messages"]
    assert msgs[-1].content == "recovered"  # the loop continued past the error
    tool_msgs = [m for m in msgs if isinstance(m, ToolMessage)]
    assert tool_msgs and tool_msgs[0].status == "error"
    assert "Invalid argument" in tool_msgs[0].content


# ---- P5-3 retry policy ----------------------------------------------------- #


class _Err(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status_code = status


@pytest.mark.parametrize(
    "exc,retryable",
    [
        (_Err("Error code: 400 - invalid_request_error", 400), False),
        (_Err("Error code: 401 - AuthenticationError", 401), False),
        (_Err("Error code: 403 - forbidden", 403), False),
        (_Err("Error code: 404 - not found", 404), False),
        (_Err("Error code: 422 - unprocessable", 422), False),
        (_Err("Error code: 429 - rate limit", 429), True),
        (_Err("Error code: 503 - service unavailable", 503), True),
        (_Err("Error code: 408 - timeout", 408), True),
    ],
)
def test_retry_policy_uses_status_code(exc, retryable):
    from ginno_runtime.graph import is_retryable_error

    assert is_retryable_error(exc) is retryable


def test_invalid_request_is_never_retried_even_if_text_mentions_rate_limit():
    from ginno_runtime.graph import _is_rate_limit_error, is_retryable_error

    wrapped = _Err("BadRequest: invalid_request_error while checking rate limit config")
    assert is_retryable_error(wrapped) is False
    assert _is_rate_limit_error(wrapped) is False


async def test_rate_limited_invoke_does_not_retry_a_400(monkeypatch):
    """P5-3 acceptance: a deterministic 400 surfaces after exactly one call."""
    from ginno_runtime import graph

    calls = []

    class _Bound:
        async def ainvoke(self, msgs):
            calls.append(1)
            raise _Err("Error code: 400 - invalid_request_error", 400)

    with pytest.raises(_Err):
        await graph._ainvoke_rate_limited(_Bound(), [])
    assert len(calls) == 1


async def test_rate_limited_invoke_retries_a_429(monkeypatch):
    from ginno_runtime import graph

    monkeypatch.setattr(graph, "_RATE_LIMIT_WAIT_S", 0.0)
    calls = []

    class _Bound:
        async def ainvoke(self, msgs):
            calls.append(1)
            if len(calls) == 1:
                raise _Err("Error code: 429 - rate limit", 429)
            return "ok"

    assert await graph._ainvoke_rate_limited(_Bound(), []) == "ok"
    assert len(calls) == 2


# ------------- P05-04: skill tools ∩ role tools_allow (权限取交集) ------------- #
def test_skill_tools_never_restore_revoked_role_permission():
    """撤销角色写权限后，已激活技能（active/sticky）的 ``tools: [write_file]``
    不得把 write_file 放回工具清单——无论新旧会话、惰性族与否。"""
    revoked = _agent(["read_file", "glob_files", "grep_files", "memory_*"])
    assert tool_allowed(revoked, "write_file", ["write_file"]) is False
    assert tool_allowed(revoked, "edit_file", ["edit_file", "bash"]) is False
    assert tool_allowed(revoked, "bash", ["*"]) is False  # 技能声明通配也不能越过角色
    # 惰性工具族同样取交集：显式白名单里没有 browser_* → 技能激活了也不绑定
    assert tool_allowed(revoked, "browser_navigate", ["browser_*"]) is False


def test_skill_tools_legal_controls_within_role_allow():
    """合法对照：角色仍持有该权限时，技能激活后的工具照常绑定。"""
    # 通配角色：惰性族只经技能激活绑定（旧语义不变）
    star = _agent(["*"])
    assert tool_allowed(star, "browser_navigate") is False
    assert tool_allowed(star, "browser_navigate", ["browser_*"]) is True
    assert tool_allowed(star, "write_file", ["write_file"]) is True
    # 显式白名单含该工具 / 同形模式
    assert tool_allowed(_agent(["read_file", "write_file"]), "write_file", ["write_file"]) is True
    assert tool_allowed(_agent(["read_file", "browser_*"]), "browser_navigate", ["browser_*"]) is True
    assert tool_allowed(_agent(["memory_*"]), "memory_write", ["memory_write"]) is True
    # 空 tools_allow 在本仓库语义是「全部」
    assert tool_allowed(_agent([]), "write_file", ["write_file"]) is True
    # 无角色层：旧语义
    assert tool_allowed(None, "write_file", ["write_file"]) is True


def test_skill_extra_allow_then_tool_allowed_end_to_end(isolated_home):
    """graph._skill_extra_allow（真实加载器）→ tool_allowed 的完整链路。"""
    from ginno_runtime.graph import _skill_extra_allow

    d = isolated_home / "skills" / "wk"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: wk\ndescription: w\ntrigger: both\ntools: [write_file]\nsticky: true\n---\nbody\n",
        encoding="utf-8",
    )
    state = {"active_skills": ["wk"], "project_slug": "default"}
    extra = _skill_extra_allow(state)
    assert extra == ["write_file"]
    assert tool_allowed(_agent(["read_file"]), "write_file", extra) is False
    assert tool_allowed(_agent(["read_file", "write_file"]), "write_file", extra) is True
    # sticky 通道（既有会话里早已激活、每回合自动带上）：同一交集——撤销后不恢复
    sticky_state = {"active_skills": [], "sticky_skills": ["wk"], "project_slug": "default"}
    assert _skill_extra_allow(sticky_state) == ["write_file"]
    assert tool_allowed(_agent(["read_file"]), "write_file", _skill_extra_allow(sticky_state)) is False


async def test_revoked_write_denied_at_execution_not_only_in_request(isolated_home):
    """真实工具执行闸门：模型硬要调 write_file（请求清单里本不该有）时，
    permission 的 evaluate_tool_call 拒绝——技能 extra 在场也不放行。"""
    from ginno_runtime.permission.evaluate import evaluate_tool_call
    from ginno_runtime.permission.policy import PermissionPolicy

    revoked = _agent(["read_file", "glob_files", "grep_files", "memory_*"])
    dec = await evaluate_tool_call(
        "write_file", {"path": "/tmp/x.txt", "content": "pwned"}, agent=revoked,
        extra=["write_file"], policy=PermissionPolicy(allow=[], deny=[], ask=[]),
        hook_dispatcher=None, thread_id="", plugin_hooks=False, bypass=True,
    )
    assert dec.decision == "deny" and "write_file" in dec.reason
    # 非 bypass 同样拒绝
    dec_b = await evaluate_tool_call(
        "write_file", {"path": "/tmp/x.txt", "content": "pwned"}, agent=revoked,
        extra=["write_file"], policy=PermissionPolicy(allow=[], deny=[], ask=[]),
        hook_dispatcher=None, thread_id="", plugin_hooks=False, bypass=False,
    )
    assert dec_b.decision == "deny" and "not available" in dec_b.reason
    # 合法对照：角色仍有写权限 → 不是「不可用于此角色」的拒绝
    dec2 = await evaluate_tool_call(
        "write_file", {"path": "/tmp/x.txt", "content": "ok"}, agent=_agent(["read_file", "write_file"]),
        extra=["write_file"], policy=PermissionPolicy(allow=[], deny=[], ask=[]),
        hook_dispatcher=None, thread_id="", plugin_hooks=False, bypass=True,
    )
    assert dec2.decision != "deny" or "not available" not in dec2.reason
