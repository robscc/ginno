"""Exercise the shipped Wiki workflow through its real REST run entry."""

from __future__ import annotations

import json
import time

import pytest

from ginno_runtime.testing.fake_model import ScriptedChatModel, script
from ginno_runtime.workflows.store import _SEED, ensure_seeded, get_def, update_def

pytestmark = pytest.mark.e2e


def _run(client, only=None):
    options = {"workflow_id": "wiki-compile"}
    if only:
        options["context_override"] = {"only": [only]}
    response = client.post("/api/workflow_runs", json=options).json()
    assert response["ok"], response
    run = response["run"]["id"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = client.get("/api/kb/wiki/compile", params={"run_id": run}).json()
        assert row["ok"], row
        if row["status"] in {"failed", "interrupted", "cancelled"}:
            pytest.fail(str(row))
        if row["status"] == "done" and row.get("report"):
            events = client.get(f"/api/workflow_runs/{run}/events").json()["events"]
            return row["report"], events
        time.sleep(0.03)
    pytest.fail(f"compile result did not arrive: {row}")


def _draft(name):
    return script(text="WRITE_JSON " + json.dumps({"compiled": {"doc": name, "markdown": "# Verified\n\nRetain for 30 days."}}))


@pytest.mark.parametrize("parallel", ["0", "1"])
def test_seed_compiles_skips_nothing_to_do_and_retries_only_failed(client, kb_vault, patch_build_model, monkeypatch, parallel):
    monkeypatch.setenv("GINNO_WF_PARALLEL", parallel)
    raw = kb_vault / "Ginno/Raw"
    raw.mkdir()
    first = raw / "a.md"
    second = raw / "b.md"
    first.write_text("---\nsource_session: draft-session\n---\n# A\n\nKeep original A.", encoding="utf-8")
    second.write_text("# B\n\nKeep original B.", encoding="utf-8")
    index = kb_vault / "Ginno/Wiki/INDEX.md"
    index.write_text("# Handwritten index", encoding="utf-8")
    original = [path.read_bytes() for path in (first, second, index)]
    patch_build_model(ScriptedChatModel(scripts=[_draft("Ginno/Raw/a.md"), script(text="No draft.")]))
    prep = client.get("/api/kb/wiki/compile").json()
    assert prep["pending"] == 2 and prep["wiki_dir"] == "Ginno/Wiki"
    first_report, _ = _run(client)
    assert len(first_report["written"]) == 1 and first_report["failed"] == [{"doc": "Ginno/Raw/b.md", "reason": "draft_missing"}]
    assert first_report["index"]["path"] == "Ginno/Wiki/GINNO-INDEX.md"
    written = kb_vault / first_report["written"][0]["page"]
    assert "Retain for 30 days" in written.read_text()
    assert "Ginno/Raw/a.md" in written.read_text()
    draft = client.get("/api/kb/wiki/page", params={"path": "Ginno/Raw/a.md"}).json()
    assert draft["compiled_page"] == first_report["written"][0]["page"]
    generated = written.read_bytes()
    retry = ScriptedChatModel(scripts=[_draft("Ginno/Raw/b.md")])
    patch_build_model(retry)
    second_report, _ = _run(client, only="Ginno/Raw/b.md")
    assert len(second_report["written"]) == 1 and not second_report["failed"]
    assert [path.read_bytes() for path in (first, second, index)] == original
    assert written.read_bytes() == generated
    assert client.get("/api/kb/wiki/compile").json()["pending"] == 0
    before_calls = retry._i
    empty_report, events = _run(client)
    assert any(event["kind"] == "loop_skip" for event in events)
    assert empty_report["written"] == [] and retry._i == before_calls


def test_plain_folder_is_search_only_and_shipped_seed_upgrades(client, tmp_path):
    (tmp_path / "note.md").write_text("# Note", encoding="utf-8")
    assert client.post("/api/kb/wiki/import", json={"path": str(tmp_path)}).json()["ok"]
    assert client.get("/api/kb/wiki/compile").json()["ok"] is False
    assert not (tmp_path / "INDEX.md").exists()
    seed = next(item for item in _SEED if item["id"] == "wiki-compile")
    current = get_def("wiki-compile")
    assert current is not None
    legacy = json.loads(json.dumps(seed["dsl"]))
    next(node for node in legacy["nodes"] if node["id"] == "compile")["over"] = "{{plan.files}}"
    # simulate an old version on disk, then run the same seeding path used at runtime startup
    changed = update_def("wiki-compile", {"dsl": legacy})
    assert changed
    ensure_seeded()
    updated = get_def("wiki-compile")
    assert updated["version"] > changed["version"]
    assert next(node["over"] for node in updated["dsl"]["nodes"] if node["id"] == "compile") == "plan.files"
