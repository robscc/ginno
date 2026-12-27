"""Unit tests for the agent-facing tool wrappers (workflow/render/artifact)."""

from __future__ import annotations

import pytest

from ginno_runtime.tools import artifact_tools, render_tools, workflow_tools

pytestmark = pytest.mark.unit


# ---------------------------- workflow ---------------------------- #
def test_workflow_create_and_list(isolated_home):
    out = workflow_tools.workflow_create.invoke(
        {"name": "WF", "description": "d", "steps_json": '[{"title": "a"}, {"title": "b"}]'}
    )
    assert "created workflow" in out
    assert "WF" in workflow_tools.workflow_list.invoke({})


def test_workflow_get_returns_dsl_and_node_types(isolated_home):
    from ginno_runtime import workflows as wf_store

    wf = wf_store.create_def(
        {
            "name": "gated",
            "description": "has a human gate",
            "dsl": {
                "entry": "s1",
                "nodes": [
                    {"id": "s1", "type": "step", "agent": "dev", "goal": "prep"},
                    {"id": "gate", "type": "human", "question": "ok?"},
                ],
                "edges": [{"from": "s1", "to": "gate"}],
            },
        }
    )
    out = workflow_tools.workflow_get.invoke({"workflow_id": wf["id"]})
    assert wf["id"] in out
    assert "gated" in out
    assert "gate=human" in out
    assert '"type": "human"' in out
    assert "first-class interrupt" in out
    missing = workflow_tools.workflow_get.invoke({"workflow_id": "nope"})
    assert "not found" in missing


def test_workflow_create_bad_json(isolated_home):
    out = workflow_tools.workflow_create.invoke({"name": "WF", "description": "d", "steps_json": "not json"})
    assert "not valid JSON" in out


def test_workflow_run_populates_cache(isolated_home):
    workflow_tools.workflow_create.invoke(
        {"name": "WF", "description": "d", "steps_json": '[{"title": "a"}]'}
    )
    out = workflow_tools.workflow_run.invoke({"name": "WF"})
    assert "started run_id=" in out
    assert len(workflow_tools.RUN_CACHE) == 1


def test_workflow_run_unknown(isolated_home):
    out = workflow_tools.workflow_run.invoke({"name": "ghost"})
    assert "not found" in out


def test_workflow_step_advances(isolated_home):
    workflow_tools.workflow_create.invoke(
        {"name": "WF", "description": "d", "steps_json": '[{"title": "a"}]'}
    )
    run_msg = workflow_tools.workflow_run.invoke({"name": "WF"})
    run_id = run_msg.split("run_id=")[1].split(" ")[0]
    step_id = run_msg.split("[")[1].split("]")[0]
    out = workflow_tools.workflow_step.invoke({"run_id": run_id, "step_id": step_id, "status": "done"})
    assert "1/1 steps complete" in out


# ----------------------- structured output ----------------------- #
def test_render_widget_returns_summary(isolated_home):
    out = render_tools.render_widget.invoke({"kind": "stat_list", "data": {"title": "x"}, "summary": "done"})
    assert out == "done"


def test_attach_ref_returns_label(isolated_home):
    out = render_tools.attach_ref.invoke({"kind": "file", "name": "notes.md"})
    assert "file" in out and "notes.md" in out


def test_artifact_register_returns_confirmation(isolated_home):
    out = artifact_tools.artifact_register.invoke({"kind": "doc", "name": "spec.md"})
    assert "doc" in out and "spec.md" in out


def test_tool_name_sets():
    assert render_tools.RENDER_TOOL_NAMES == {"render_widget", "attach_ref"}
    assert "workflow_get" in workflow_tools.WORKFLOW_TOOL_NAMES
    assert "workflow_propose_edit" in workflow_tools.WORKFLOW_DEV_TOOL_NAMES
    assert "workflow_get" not in workflow_tools.WORKFLOW_DEV_TOOL_NAMES
