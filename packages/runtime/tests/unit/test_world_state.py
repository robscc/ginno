"""Unit tests for the WorldState engine (plan C1/C2, sections A1/A3/A4/A6/A7)."""

from __future__ import annotations

from datetime import datetime

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.world_state import (
    UPDATE_MSG_PREFIX,
    WEEKDAYS_EN,
    EnvironmentSection,
    McpSection,
    MemorySection,
    PermissionsSection,
    SessionCtx,
    SkillsSection,
    WorldState,
    context_settings,
    diff_snapshots,
    render_update,
    sync_world_state,
    world_state_path,
)

pytestmark = pytest.mark.unit


def ctx(**kw) -> SessionCtx:
    # tool_policy = 服务端构造 ctx 时附带的会话策略载体（真实会话 dict）。测试里
    # 的 "s1" 不在注册表也不落盘：没有载体时 SkillsSection 按「未知 sid」归零
    # （skills/policy.py REASON_SESSION_UNKNOWN），带上载体才是生产口径。
    base = dict(session_id="s1", project_slug="default", agent_id=None,
                tool_policy={"id": "s1", "project_slug": "default"})
    base.update(kw)
    return SessionCtx(**base)


# --------------------------------------------------------------------------- #
# environment section (A1)
# --------------------------------------------------------------------------- #
def test_environment_snapshot_fields():
    snap = EnvironmentSection().snapshot(ctx())
    assert snap["date"] == datetime.now().astimezone().strftime("%Y-%m-%d")
    assert snap["weekday"] in WEEKDAYS_EN  # default prompt language is English
    assert "UTC" in snap["tz"]
    assert snap["os"]
    assert snap["ginno_home"] == str(paths.home())
    assert snap["project_slug"] == "default"
    assert snap["workspace"] == ""  # absent until the session supplies one


def test_environment_workspace_carried_and_rendered():
    """F1 unfreeze (2026-08 incident): the model must see its workspace."""
    sec = EnvironmentSection()
    snap = sec.snapshot(ctx(workspace="/tmp/gw/projects/default/sessions/abc"))
    assert snap["workspace"] == "/tmp/gw/projects/default/sessions/abc"
    out = sec.render(snap)
    assert "<workspace>" in out and "/tmp/gw/projects/default/sessions/abc" in out
    # without a workspace the tag is omitted (legacy/workflow contexts)
    assert "<workspace>" not in sec.render(sec.snapshot(ctx()))


def test_environment_render_shape():
    sec = EnvironmentSection()
    out = sec.render(sec.snapshot(ctx()))
    assert out.startswith("<environment>") and out.endswith("</environment>")
    assert "<date>" in out and "<os>" in out
    # no clock time in the stable layer (cache discipline)
    assert datetime.now().strftime("%H:%M") not in out


def test_environment_update_only_on_date_change():
    sec = EnvironmentSection()
    base = sec.snapshot(ctx())
    assert sec.update_text(base, dict(base)) is None
    changed = dict(base, date="2030-01-01", weekday="星期二")
    assert "2030-01-01" in sec.update_text(base, changed)


# --------------------------------------------------------------------------- #
# permissions section (A3)
# --------------------------------------------------------------------------- #
def test_permissions_reflects_bypass(isolated_home):
    paths.ensure_layout()
    sec = PermissionsSection()
    snap = sec.snapshot(ctx())
    # isolated_home default settings: bypass_permissions True (seeded layout)
    assert snap["bypass"] in (True, False)
    # toggle and re-read live
    sp = paths.settings_path()
    s = json.loads(sp.read_text())
    s["bypass_permissions"] = False
    sp.write_text(json.dumps(s))
    snap2 = sec.snapshot(ctx())
    assert snap2["bypass"] is False
    assert "Approval mode" in sec.render(snap2)
    text = sec.update_text(snap, snap2)
    assert text is not None and "approval mode" in text


# --------------------------------------------------------------------------- #
# agent section (A4)
# --------------------------------------------------------------------------- #
def test_agent_section_prompt_edit_detected(isolated_home):
    paths.ensure_layout()
    from ginno_runtime import agents as agents_reg

    agent = agents_reg.list_agents()[0]
    c = ctx(agent_id=agent.id, all_tool_names=["read_file", "render_widget"])
    from ginno_runtime.world_state import AgentSection

    sec = AgentSection()
    before = sec.snapshot(c)
    assert before["agent_id"] == agent.id
    assert before["name"] == agent.name
    assert before["tool_count"] >= 1

    # simulate a prompt edit through the registry store (Settings → Agent 管理)
    new_prompt = (agent.system_prompt or "") + "\n(new rule)"
    agents_reg.update_agent(agent.id, {"system_prompt": new_prompt})

    after = sec.snapshot(c)
    assert after["prompt_hash"] != before["prompt_hash"]
    text = sec.update_text(before, after)
    assert text is not None and "persona prompt" in text


def test_agent_section_switch_detected(isolated_home):
    paths.ensure_layout()
    from ginno_runtime import agents as agents_reg
    from ginno_runtime.world_state import AgentSection

    agents = agents_reg.list_agents()
    assert len(agents) >= 2, "seed registry should have >=2 agents"
    a, b = agents[0], agents[1]
    sec = AgentSection()
    before = sec.snapshot(ctx(agent_id=a.id))
    after = sec.snapshot(ctx(agent_id=b.id))
    text = sec.update_text(before, after)
    assert text is not None and b.name in text and "Switched to" in text


# --------------------------------------------------------------------------- #
# skills section (A6 budget)
# --------------------------------------------------------------------------- #
def test_skills_budget_truncates(isolated_home):
    home = isolated_home
    for i in range(30):
        d = home / "skills" / f"skill{i:02d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: skill{i:02d}\ndescription: does many useful things number {i}\n"
            "trigger: both\n---\n\nBody.\n",
            encoding="utf-8",
        )
    sp = paths.settings_path()
    settings = json.loads(sp.read_text()) if sp.exists() else {}
    settings["context"] = {"skills_index_max_chars": 300}
    paths.settings_path().write_text(json.dumps(settings))

    sec = SkillsSection()
    snap = sec.snapshot(ctx(project_slug="default"))
    # 30 user skills + the always-present builtin "todo" and "browser" skills
    # (browser rides the lazy-activation ladder; default settings enable it).
    assert snap is not None and len(snap["names"]) == 32
    assert "todo" in snap["names"] and "browser" in snap["names"]
    assert len(snap["index"]) <= 300 + 150  # budget + tail note slack (en note ~110 chars)
    assert "not listed" in snap["index"]  # tail note about dropped skills


def test_skills_change_detection(isolated_home):
    sec = SkillsSection()
    # Since the 2026-08 incident the snapshot exists even with ZERO user
    # skills — the install-dir context is most needed exactly then. The
    # builtin tier (todo, browser) is always present, so names is never empty.
    before = sec.snapshot(ctx())
    assert before is not None and before["names"] == ["browser", "todo"]
    d = isolated_home / "skills" / "hello"
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        "---\nname: hello\ndescription: hi\ntrigger: both\n---\n\nB.\n", encoding="utf-8"
    )
    after = sec.snapshot(ctx())
    assert sorted(after["names"]) == ["browser", "hello", "todo"]
    text = sec.update_text(before, after)
    assert text and "hello" in text
    # unchanged names stay silent even though dirs/can_manage are in the snap
    assert sec.update_text(after, dict(after)) is None


def test_skills_render_carries_install_context(isolated_home):
    """The model must know WHERE skills live and HOW to install them."""
    paths.ensure_layout()
    sec = SkillsSection()
    out = sec.render(sec.snapshot(ctx(project_slug="default")))
    assert str(paths.global_skills_dir()) in out
    assert str(paths.project_skills_dir("default")) in out
    assert "SKILL.md" in out and "frontmatter" in out
    # agent None → tools_allow ["*"] → management guidance present
    assert "install_skills" in out
    assert 'target="agent"' in out
    assert str(paths.agent_skills_dir("dev")) in sec.render(sec.snapshot(ctx(agent_id="dev")))
    # All four install targets are advertised, and the repo one names the
    # parameter it needs so the model does not invent a path.
    assert 'target="global"' in out
    assert 'target="project"' in out
    assert 'target="repo"' in out
    assert "project_dir" in out
    assert ".claude/skills" in out


def test_skills_render_is_byte_stable(isolated_home):
    """Prefix-cache guard: the discovered-project list is VOLATILE and must
    never reach the stable layer. Two renders under different project
    registries must be identical — the dynamic values belong in [turn
    context], which is rebuilt per turn and never cached."""
    paths.ensure_layout()
    sec = SkillsSection()
    before = sec.render(sec.snapshot(ctx(project_slug="default")))

    # Populate a session's project registry directly (the render reads none of
    # it — that is the assertion).
    reg = paths.project_sessions_dir("default") / "s1.projects.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(
        json.dumps(
            {
                "roots": [
                    {
                        "path": "/Users/me/work/claude-agent-team",
                        "name": "claude-agent-team",
                        "markers": [".git", ".claude"],
                        "has_claude": True,
                        "claude_skills": 14,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    after = sec.render(sec.snapshot(ctx(project_slug="default")))
    assert before == after
    assert "claude-agent-team" not in after


def test_skills_management_gated_by_tools_allow(isolated_home):
    from ginno_runtime.agents.registry import AgentConfig

    paths.ensure_layout()
    from ginno_runtime import agents as agents_reg

    # register an agent whose allowlist excludes the skill tools
    agents_reg.create_agent(
        AgentConfig(id="narrow", name="Narrow", tools_allow=["read_file"]).to_dict()
    )
    sec = SkillsSection()
    out = sec.render(sec.snapshot(ctx(agent_id="narrow")))
    assert "install_skills" not in out  # no guidance for a tool it can't call
    assert str(paths.global_skills_dir()) in out  # dirs stay visible (harmless)


# --------------------------------------------------------------------------- #
# mcp section (A7)
# --------------------------------------------------------------------------- #
def test_mcp_section_change_text():
    sec = McpSection()
    assert sec.snapshot(ctx(mcp_tool_names=[])) is None
    before = sec.snapshot(ctx(mcp_tool_names=["a", "b"]))
    after = sec.snapshot(ctx(mcp_tool_names=["a", "b", "c"]))
    text = sec.update_text(before, after)
    assert text and "2 → 3" in text
    assert sec.update_text(before, before) is None


def test_mcp_section_filters_by_agent_allow():
    """2026-08-10 incident: the section announced MCP tools the active role's
    tools_allow excluded (111→127 global while the agent could call 17), and
    the model went hunting for tools it could never reach. The count must be
    from the agent's perspective."""
    from ginno_runtime.agents.registry import AgentConfig

    sec = McpSection()
    names = [
        "mcp_钉钉文档_get_document_content",
        "mcp_钉钉待办_get_user_todos",
        "mcp_火山引擎联网搜索服务_search",
    ]
    narrow = AgentConfig(id="narrow", name="N", tools_allow=["mcp_火山*"])
    snap = sec.snapshot(ctx(mcp_tool_names=names, agent=narrow))
    assert snap == {
        "count": 1,
        "hash": McpSection().snapshot(
            ctx(mcp_tool_names=["mcp_火山引擎联网搜索服务_search"], agent=narrow)
        )["hash"],
    }

    # allow list covering none of the MCP tools → section absent entirely
    none_allowed = AgentConfig(id="none", name="N", tools_allow=["read_file"])
    assert sec.snapshot(ctx(mcp_tool_names=names, agent=none_allowed)) is None

    # wildcard keeps everything (parity with the pre-fix behaviour)
    star = AgentConfig(id="star", name="S", tools_allow=["*"])
    assert sec.snapshot(ctx(mcp_tool_names=names, agent=star))["count"] == 3


# --------------------------------------------------------------------------- #
# WorldState assembly + diff + update rendering
# --------------------------------------------------------------------------- #
def test_world_state_render_contains_sections(isolated_home):
    paths.ensure_layout()
    ws = WorldState(ctx(agent_id=None))
    out = ws.render_system()
    assert "<environment>" in out
    assert "<permissions>" in out
    assert "operating in this turn as" in out  # agent section


def test_diff_and_render_update_merged(isolated_home):
    paths.ensure_layout()
    old = {
        "environment": {"date": "2026-08-03", "weekday": "星期一"},
        "mcp": {"count": 1, "hash": "abc"},
    }
    new = {
        "environment": {"date": "2026-08-04", "weekday": "星期二"},
        "mcp": {"count": 2, "hash": "def"},
    }
    changes = diff_snapshots(old, new)
    assert {c[0] for c in changes} == {"environment", "mcp"}
    text, chip = render_update(changes)
    assert text.startswith(UPDATE_MSG_PREFIX)
    assert "2026-08-04" in text and "1 → 2" in text
    assert {c["section"] for c in chip} == {"environment", "mcp"}


def test_diff_removed_section():
    old = {"mcp": {"count": 2, "hash": "x"}}
    changes = diff_snapshots(old, {})
    assert changes and changes[0][0] == "mcp"


def test_sync_world_state_baseline_flow(isolated_home):
    paths.ensure_layout()
    c = ctx(session_id="sess-x")
    # first sync: baseline recorded, nothing announced
    text, chip = sync_world_state(c)
    assert text is None and chip == []
    assert world_state_path("default", "sess-x").exists()

    # unchanged world: still silent
    text, chip = sync_world_state(c)
    assert text is None and chip == []

    # simulate date rollover by editing the stored baseline
    p = world_state_path("default", "sess-x")
    data = json.loads(p.read_text())
    data["snapshot"]["environment"]["date"] = "1999-12-31"
    p.write_text(json.dumps(data))
    text, chip = sync_world_state(c)
    assert text is not None and "Date updated" in text
    assert chip and chip[0]["section"] == "environment"


def test_goal_section_renders_and_announces(isolated_home):
    from ginno_runtime.goals import store as goal_store
    from ginno_runtime.world_state import GoalSection

    sec = GoalSection()
    # no goal -> section absent
    assert sec.snapshot(ctx()) is None

    goal_store.create_goal("default", "s1", "Write the report", agent_id="dev")
    snap = sec.snapshot(ctx())
    assert snap is not None and snap["status"] == "active"
    rendered = sec.render(snap)
    assert "<goal>" in rendered and "Write the report" in rendered
    assert "complete" in rendered  # guidance mentions completion discipline

    # creation + status transitions announce via update_text
    assert sec.update_text(None, snap) == "Long-running goal set: Write the report"
    paused = dict(snap, status="paused")
    assert "Goal paused." in sec.update_text(snap, paused)
    done = dict(snap, status="complete")
    assert "Goal achieved." in sec.update_text(snap, done)
    # accounting churn (turns_used) must NOT announce
    churn = dict(snap, turns_used=5)
    assert sec.update_text(snap, churn) is None


def test_goal_in_stable_system_prompt(isolated_home):
    """An active goal reaches the model in the STABLE system layer on every
    turn (goal-design.md §4.3.2), not just continuation turns."""
    from ginno_runtime import agents as agents_reg
    from ginno_runtime.goals import store as goal_store
    from ginno_runtime.graph import build_stable_system

    goal_store.create_goal("default", "s1", "Research Pop Mart stock", agent_id="dev")
    system = build_stable_system(
        agents_reg.get_agent("dev"),
        project_slug="default",
        all_tools=[],
        agent_id="dev",
        session_id="s1",
    )
    assert "<goal>" in system and "Research Pop Mart stock" in system

    # paused goal no longer instructs autonomous pursuit
    goal_store.update_status("default", "s1", "paused")
    system_paused = build_stable_system(
        agents_reg.get_agent("dev"),
        project_slug="default",
        all_tools=[],
        agent_id="dev",
        session_id="s1",
    )
    assert "已暂停" in system_paused or "paused" in system_paused


def test_context_settings_defaults_and_override(isolated_home):
    s = context_settings()
    assert s["world_state"] is True
    assert s["compact_threshold_tokens"] == 500000
    paths.settings_path().write_text(
        json.dumps({"context": {"compact_threshold_tokens": 123, "bogus_key": 1}})
    )
    s2 = context_settings()
    assert s2["compact_threshold_tokens"] == 123
    assert "bogus_key" not in s2


# --------------------------------------------------------------------------- #
# memory section (A5 budget)
# --------------------------------------------------------------------------- #
def test_memory_render_budget_truncates(isolated_home):
    """Memory rides the STABLE system layer and is re-read from disk every
    call — uncapped growth enlarged the cache prefix on every edit. Rendering
    must respect the budget and leave a pointer to the files."""
    assert context_settings()["memory_max_chars"] == 8000
    sec = MemorySection()
    snap = {"global_hash": "h", "agent_hash": "h",
            "global": "记" * 20000, "agent": ""}
    out = sec.render(snap)
    assert len(out) < 9000  # budget + truncation note
    assert "truncated" in out
    # snapshot keeps the FULL text (change detection unaffected)
    assert len(snap["global"]) == 20000


def test_memory_render_under_budget_untouched(isolated_home):
    sec = MemorySection()
    snap = {"global_hash": "h", "agent_hash": "h",
            "global": "small memory", "agent": ""}
    out = sec.render(snap)
    assert "small memory" in out and "truncated" not in out


def test_memory_budget_override(isolated_home):
    paths.settings_path().write_text(
        json.dumps({"context": {"memory_max_chars": 100}})
    )
    sec = MemorySection()
    snap = {"global_hash": "h", "agent_hash": "h",
            "global": "x" * 500, "agent": ""}
    out = sec.render(snap)
    assert len(out) < 300 and "truncated" in out  # budget + fixed en note (~162 chars)


@pytest.mark.parametrize("prefixed", [True, False])
def test_legacy_tool_changes_keep_other_context_rows(prefixed):
    from langchain_core.messages import HumanMessage

    from ginno_runtime import context_activity
    from ginno_runtime.api.messages_ui import _messages_to_ui

    body = ("- Available tool count in your current role changed: 51 → 154.\n"
            "- MCP 工具已更新：103 → 103 个。\n- Skills 已更新：新增 demo。")
    content = f"{UPDATE_MSG_PREFIX}\n{body}" if prefixed else body
    messages = [HumanMessage(id="legacy-tools", content=content)]
    rows = _messages_to_ui(messages, "dev")
    assert rows[0]["blocks"] == [{"kind": "context", "text": "- Skills 已更新：新增 demo。"}]
    activity = context_activity.history("default", "fixture", messages)
    assert {(row["kind"], row["previous_count"], row["count"]) for row in activity} == {
        ("role_tools", 51, 154), ("mcp_tools", 103, 103),
    }


def test_tool_change_activity_id_survives_checkpoint_rewrite():
    from langchain_core.messages import HumanMessage

    from ginno_runtime import context_activity
    from ginno_runtime.compaction import _copy_with_new_id

    sid = "tool-changes"
    saved = context_activity.record("default", sid, [
        {"id": "world:turn-1:mcp_tools", "kind": "mcp_tools", "previous_count": 0, "count": 103},
    ])
    message = HumanMessage(id="old-scaffold", content=f"{UPDATE_MSG_PREFIX}\n- MCP tools updated: 0 → 103.",
                           additional_kwargs={"ginno_context_activity_turn_id": "turn-1"})
    rewritten = _copy_with_new_id(message)
    assert context_activity.history("default", sid, [rewritten]) == saved
    context_activity.clear("default", sid)
    recovered, = context_activity.history("default", sid, [rewritten])
    assert recovered == {key: value for key, value in saved[0].items() if key != "at"}
