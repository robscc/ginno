"""Studio preview and guarded run creation share scheduled input semantics."""

from copy import deepcopy

import pytest

from ginno_runtime.testing.fake_model import ScriptedChatModel, script
from ginno_runtime.workflows import store

pytestmark = pytest.mark.api


@pytest.fixture
def recipe():
    return store.create_def({
        "name": "Confirm inputs",
        "dsl": {
            "entry": "s1",
            "nodes": [{"id": "s1", "type": "llm", "prompt": "{{context.text}}"}],
            "edges": [],
            "context": {
                "schema": {"required": ["text", "count", "flag"]},
                "initial": {"text": "default", "count": 0, "flag": False, "extra": [1]},
            },
        },
    })


def test_preview_and_creation_share_missing_input_rules(client, recipe):
    workflow_id = recipe["id"]
    inputs = {"expected_version": 1, "context_override": {"text": " \t "}}
    preview = client.post(f"/api/workflows/{workflow_id}/run-preview", json=inputs)
    assert preview.status_code == 200, preview.text
    assert preview.json() == {
        "version": 1,
        "effective_parameters": {"text": " \t ", "count": 0, "flag": False, "extra": [1]},
        "missing_inputs": ["text"],
    }
    blocked = client.post("/api/workflow_runs", json={"workflow_id": workflow_id, **inputs})
    assert blocked.status_code == 422
    assert blocked.json() == {"ok": False, "missing_inputs": ["text"]}
    assert store.list_runs(workflow_id=workflow_id) == []


def test_changes_between_preview_and_confirmation_reject_stale_version(client, recipe):
    workflow_id = recipe["id"]
    preview_url = f"/api/workflows/{workflow_id}/run-preview"
    result = client.post(preview_url, json={"expected_version": 1}).json()
    dsl = deepcopy(recipe["dsl"])
    dsl["context"]["initial"]["text"] = "new default"
    assert store.update_def(workflow_id, {"dsl": dsl})["version"] == 2
    stale = {"expected_version": result["version"], "context_override": result["effective_parameters"]}
    assert client.post(preview_url, json=stale).status_code == 409
    assert client.post("/api/workflow_runs", json={"workflow_id": workflow_id, **stale}).status_code == 409
    assert store.list_runs(workflow_id=workflow_id) == []
    assert client.post(preview_url, json={"expected_version": 2}).json()["effective_parameters"]["text"] == "new default"


def test_confirmed_parameters_reach_engine_and_legacy_callers_keep_optional_gate(client, monkeypatch, recipe):
    observed = []

    class RecordingModel(ScriptedChatModel):
        def _next(self, messages=None):
            observed.append(messages[-1].content)
            return super()._next(messages)

    monkeypatch.setattr(
        "ginno_runtime.api.workflows.build_model",
        lambda *args, **kwargs: RecordingModel(scripts=[script(text="done")]),
    )
    workflow_id = recipe["id"]
    inputs = {"expected_version": 1, "context_override": {"text": "confirmed"}}
    preview = client.post(f"/api/workflows/{workflow_id}/run-preview", json=inputs).json()
    effective = {"text": "confirmed", "count": 0, "flag": False, "extra": [1]}
    assert preview == {"version": 1, "effective_parameters": effective, "missing_inputs": []}
    created = client.post("/api/workflow_runs", json={
        "workflow_id": workflow_id,
        "expected_version": preview["version"],
        "context_override": preview["effective_parameters"],
    })
    assert created.status_code == 200, created.text
    run = created.json()["run"]
    assert run["dsl_version"] == 1
    assert run["context_override"] == effective
    assert client.post(f"/api/workflow_runs/{run['id']}/_await").json()["run"]["status"] == "done"
    assert observed == ["confirmed"]
    assert [item["id"] for item in store.list_runs(workflow_id=workflow_id)] == [run["id"]]

    legacy = client.post("/api/workflow_runs", json={"workflow_id": workflow_id, "context_override": {"text": ""}})
    assert legacy.status_code == 200
    assert legacy.json()["run"]["context_override"] == {"text": ""}


def test_legacy_steps_allow_preview_without_schema(client):
    recipe = store.create_def({"name": "Legacy", "steps": [{"id": "s1", "title": "Start", "goal": "Do it"}]})
    result = client.post(f"/api/workflows/{recipe['id']}/run-preview", json={
        "expected_version": 1, "context_override": {"legacy_input": [1, 2]},
    })
    assert result.status_code == 200, result.text
    assert result.json() == {"version": 1, "effective_parameters": {"legacy_input": [1, 2]}, "missing_inputs": []}
    assert store.list_runs(workflow_id=recipe["id"]) == []
