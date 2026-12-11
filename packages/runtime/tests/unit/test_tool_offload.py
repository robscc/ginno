"""Experimental offload of oversized tool output (context.tool_output_offload)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool as make_tool

from ginno_runtime import settings_store
from ginno_runtime.graph import _tools_node_factory, build_graph
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call
from ginno_runtime.tool_offload import (
    MAX_FILES,
    OFFLOAD_DIR,
    OFFLOAD_MARKER,
    OFFLOAD_MARKER_EN,
    base_dir,
    save,
    truncate,
)
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.truncation import TRUNCATION_MARKER_EN, truncate_middle

pytestmark = pytest.mark.unit

BIG = "HEAD-MARK\n" + "".join(f"line-{i:04d}\n" for i in range(400)) + "TAIL-MARK\n"


@pytest.fixture(autouse=True)
def _chinese_marker(monkeypatch):
    """The marker is model-facing and bilingual; pin the locale so assertions are stable."""
    monkeypatch.setattr("ginno_runtime.tool_offload.t", lambda en, zh: zh)


def _prefer(isolated_home, **context):
    settings_store.update(lambda s: {**s, "context": {"tool_output_max_chars": 2000, "tool_output_offload": "off", **context}})


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #
def test_output_that_fits_is_returned_untouched_and_nothing_is_written(tmp_path):
    assert truncate("short", 2000, base_dir=tmp_path) == "short"
    assert truncate(BIG, 0, base_dir=tmp_path) == BIG
    assert not (tmp_path / OFFLOAD_DIR).exists()


def test_oversized_output_keeps_head_and_tail_and_saves_the_full_text(tmp_path):
    out = truncate(BIG, 2000, base_dir=tmp_path, label="mcp__srv__report")
    [saved] = (tmp_path / OFFLOAD_DIR).iterdir()
    assert saved.name.startswith("mcp-srv-report-") and saved.suffix == ".txt"
    assert saved.read_text(encoding="utf-8") == BIG
    assert out.startswith("HEAD-MARK\n")
    assert out.rstrip().endswith("TAIL-MARK")
    assert "line-0300" not in out  # the middle left the message
    assert f"{OFFLOAD_DIR}/{saved.name}" in out
    # line numbers point at the omitted span, in read_file's 1-based numbering
    # head = 120 lines + "HEAD-MARK", tail = the last 80 lines; N counts the trailing empty line
    assert "第 121–322 行" in out and "全文 403 行" in out
    assert len(out) < 2000 + 400


def test_marker_is_english_in_the_english_locale(tmp_path, monkeypatch):
    monkeypatch.setattr("ginno_runtime.tool_offload.t", lambda en, zh: en)
    out = truncate(BIG, 2000, base_dir=tmp_path)
    assert OFFLOAD_MARKER_EN in out and OFFLOAD_MARKER not in out
    assert "lines 121-322 of 403" in out


@pytest.mark.parametrize("broken", ["no-base", "file-as-base", "read-only-base", "too-large"])
def test_any_failure_falls_back_to_the_plain_truncation_marker(tmp_path, broken):
    base = tmp_path / "work"
    base.mkdir()
    if broken == "no-base":
        base = None
    elif broken == "file-as-base":
        base = tmp_path / "settings.json"
        base.write_text("{}")
    elif broken == "read-only-base":
        (base / OFFLOAD_DIR).mkdir()
        (base / OFFLOAD_DIR).chmod(0o500)
    if broken == "too-large":
        content = "x" * (5 * 1024 * 1024 + 1)
        out = truncate(content, 2000, base_dir=base)
        assert out == truncate_middle(content, 2000)
        return
    out = truncate(BIG, 2000, base_dir=base)
    assert out == truncate_middle(BIG, 2000)
    assert OFFLOAD_MARKER_EN not in out and OFFLOAD_MARKER not in out


def test_recovery_window_is_capped_oldest_first(tmp_path):
    for index in range(MAX_FILES + 3):
        assert save(f"record {index}", tmp_path) is not None
    names = sorted((tmp_path / OFFLOAD_DIR).iterdir(), key=lambda p: p.stat().st_mtime_ns)
    assert len(names) == MAX_FILES
    assert names[0].read_text() == "record 3" and names[-1].read_text() == f"record {MAX_FILES + 2}"


def test_base_dir_follows_the_file_tools(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    primary = tmp_path / "primary"
    primary.mkdir()
    assert base_dir(str(work)) == work
    assert base_dir(str(work), str(primary)) == primary
    assert base_dir(str(work), str(tmp_path / "missing")) == work


# --------------------------------------------------------------------------- #
# graph tools node
# --------------------------------------------------------------------------- #
async def _drive(tmp_path: Path, call: dict, tools, **settings):
    """Run one scripted tool call through the real graph; return the ToolMessage the model saw."""
    _prefer(None, **settings)
    seen: list = []

    class Recorder(ScriptedChatModel):
        def _next(self, messages=None):
            seen.extend(m.content for m in messages or [] if getattr(m, "type", "") == "tool")
            return super()._next(messages)

    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    model = Recorder(scripts=[script(tool_calls=[call]), script(text="done")])
    graph = build_graph(model=model, project_slug="default", workspace=str(workspace), all_tools=tools(workspace))
    await graph.ainvoke(
        {"messages": [HumanMessage(content="go")], "workspace": str(workspace), "project_slug": "default",
         "agent_id": "dev", "active_skills": [], "pending_tool_calls": []},
        config={"configurable": {"thread_id": uuid.uuid4().hex, "project_slug": "default", "agent_id": "dev"}},
    )
    [content] = seen
    return content


def _dump_tool(workspace: Path, output: str = BIG):
    def dump() -> str:
        """Return the fixture output."""
        return output

    return [make_tool("dump_report", description="Return the fixture output.")(dump)]


_DUMP = {"name": "dump_report", "args": {}, "id": "call-1", "type": "tool_call"}


async def test_the_middle_is_saved_only_when_the_switch_is_on(tmp_path, isolated_home):
    off = await _drive(tmp_path, _DUMP, _dump_tool)
    assert TRUNCATION_MARKER_EN in off and not (tmp_path / "work" / OFFLOAD_DIR).exists()

    on = await _drive(tmp_path, _DUMP, _dump_tool, tool_output_offload="spill")
    assert f"{OFFLOAD_DIR}/dump-report-" in on and TRUNCATION_MARKER_EN not in on
    assert on.startswith("HEAD-MARK\n") and on.rstrip().endswith("TAIL-MARK")
    assert "line-0300" not in on
    [saved] = (tmp_path / "work" / OFFLOAD_DIR).iterdir()
    assert saved.read_text(encoding="utf-8") == BIG


async def test_small_results_are_untouched_in_both_modes(tmp_path, isolated_home):
    small = {"name": "dump_report", "args": {}, "id": "call-1", "type": "tool_call"}
    for mode in ("off", "spill"):
        content = await _drive(tmp_path, small, lambda ws: _dump_tool(ws, "small"), tool_output_offload=mode)
        assert content == "small" and not (tmp_path / "work" / OFFLOAD_DIR).exists()


async def test_bash_keeps_its_own_spill_contract(tmp_path, isolated_home):
    settings_store.update(lambda s: {**s, "bypass_permissions": True})
    call = {"name": "bash", "args": {"command": "printf 'b%.0s' {1..5000}"}, "id": "call-1", "type": "tool_call"}
    content = await _drive(tmp_path, call, build_builtin_tools, tool_output_offload="spill")
    assert TRUNCATION_MARKER_EN in content and "b" * 1000 in content
    assert not (tmp_path / "work" / OFFLOAD_DIR).exists()


async def test_saved_file_is_readable_by_the_model_in_the_same_turn(tmp_path, isolated_home):
    _prefer(isolated_home, tool_output_offload="spill")
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "big.txt").write_text(BIG, encoding="utf-8")

    seen: list[str] = []

    class Recorder(ScriptedChatModel):
        def _next(self, messages=None):
            seen.extend(m.content for m in messages or [] if getattr(m, "type", "") == "tool")
            return super()._next(messages)

    model = Recorder(scripts=[
        script(tool_calls=[script_tool_call("read_file", {"path": "big.txt"})]),
        script(text="done"),
    ])
    graph = build_graph(model=model, project_slug="default", workspace=str(workspace), all_tools=build_builtin_tools(str(workspace)))
    await graph.ainvoke(
        {"messages": [HumanMessage(content="read it")], "workspace": str(workspace), "project_slug": "default",
         "agent_id": "dev", "active_skills": [], "pending_tool_calls": []},
        config={"configurable": {"thread_id": "t-offload", "project_slug": "default", "agent_id": "dev"}},
    )
    [seen] = seen
    assert "line-0300" not in seen and f"{OFFLOAD_DIR}/read-file-" in seen
    assert "line-0300" not in seen  # the model never saw the full output
    [saved] = (workspace / OFFLOAD_DIR).iterdir()
    assert saved.read_text(encoding="utf-8") == BIG
    # relative paths resolve against the same base, so read_file pages it back
    assert (workspace / seen.split("全文已保存到 ", 1)[1].split("，", 1)[0]).read_text(encoding="utf-8") == BIG
