"""History paging uses real checkpoints and preserves the full replay contract."""

import uuid
from datetime import datetime, timezone

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.files.images import encode_images_marker
from ginno_runtime.microcompact import CLEARED_TOOL_OUTPUT
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api


def _session(client, patch_build_model, workspace):
    patch_build_model(script(text="ok"))
    return client.post("/api/sessions", json={
        "project_slug": "default", "workspace": str(workspace), "agent_id": "dev",
    }).json()["id"]


def _save(sid, messages):
    FileCheckpointer("default").put(
        {"configurable": {"thread_id": sid}},
        {
            "v": 4, "id": str(uuid.uuid4()), "ts": datetime.now(timezone.utc).isoformat(),
            "channel_values": {"messages": messages}, "channel_versions": {"messages": 1},
            "versions_seen": {}, "updated_channels": ["messages"],
        },
        {"source": "loop", "step": 1, "parents": {}}, {"messages": 1},
    )


def _turn(i, body=None):
    messages = [HumanMessage(id=f"u-{i}", content=f"Question {i}")]
    if body is not None:
        messages.extend([
            AIMessage(id=f"tool-{i}", content="", tool_calls=[{
                "name": "bash", "args": {"command": "printf fixture"}, "id": f"call-{i}",
            }]),
            ToolMessage(id=f"result-{i}", tool_call_id=f"call-{i}", content=body),
        ])
    return [*messages, AIMessage(id=f"a-{i}", content=f"Answer {i}")]


def _ids(rows):
    return [row["id"] for row in rows]


def test_640_turns_short_page_and_whole_export(client, patch_build_model, tmp_path):
    sid = _session(client, patch_build_model, tmp_path)
    body = "[exit 0]\n" + "synthetic output fragment\n" * 235 + "tail beyond 4000"
    _save(sid, [message for i in range(640) for message in _turn(i, body)])
    endpoint = f"/api/sessions/{sid}/history"
    full = client.get(endpoint)
    short = client.get(endpoint, params={"turns": 40})
    assert set(full.json()) == {"ok", "messages", "last_error"}
    assert (len(full.json()["messages"]), len(short.json()["messages"])) == (1280, 80)
    assert len(short.content) <= len(full.content) / 10
    print(f"640 turns: full={len(full.content)} B short={len(short.content)} B")
    all_ids = []
    page = short.json()
    while True:
        all_ids[:0] = _ids(page["messages"])
        if not page["page"]["before"]:
            break
        page = client.get(endpoint, params={
            "turns": 40, "before": page["page"]["before"], "revision": page["page"]["revision"],
        }).json()
        assert page["page"]["mode"] == "prepend"
    assert all_ids == _ids(full.json()["messages"])
    block = short.json()["messages"][1]["blocks"][0]
    assert block["id"] == "call-600"
    assert block["content"] == "[exit 0]\n"
    key = block["detail"]["key"]
    assert client.get(f"{endpoint}/tools/{key}").json()["content"] == body
    other = _session(client, patch_build_model, tmp_path)
    assert client.get(f"/api/sessions/{other}/history/tools/{key}").status_code == 404
    assert client.get(f"/api/sessions/{other}/history").json() == {"ok": True, "messages": []}
    empty = client.get(f"/api/sessions/{other}/history?turns=40").json()
    assert empty["messages"] == [] and empty["page"]["before"] is None
    exported = client.get(f"/api/export/session/{sid}?format=md").text
    assert "Question 0" in exported and "Answer 639" in exported
    assert exported.count("tail beyond 4000") == 640


def test_pages_follow_projected_turns_and_checkpoint_changes(client, patch_build_model, tmp_path):
    sid = _session(client, patch_build_model, tmp_path)
    url = f"/api/sessions/{sid}/history"
    report = HumanMessage(
        content='<ginno_plan_update plan="audit">Report sentinel</ginno_plan_update>',
        additional_kwargs={"ginno_subagent_result": "plan-audit"},
    )
    messages = [
        *_turn(0, CLEARED_TOOL_OUTPUT),
        HumanMessage(content="Nameless question"), AIMessage(content="Nameless answer"),
        report, AIMessage(id="report-reply", content="Report reply"), *_turn(2), *_turn(3),
    ]
    _save(sid, messages)
    latest = client.get(url, params={"turns": 2}).json()
    assert _ids(latest["messages"]) == ["u-2", "a-2", "u-3", "a-3"]
    assert latest["page"]["notice"] is None
    cleanup, = latest["context_activity"]
    assert cleanup["kind"] == "tool_cleanup" and cleanup["count"] == 1 and cleanup["historical"]
    previous = client.get(url, params={
        "turns": 2, "before": latest["page"]["before"], "revision": latest["page"]["revision"],
    }).json()
    assert _ids(previous["messages"])[-1] == "report-reply"
    assert "Report sentinel" in str(previous["messages"][-1])
    assert all(row_id.startswith("history-") for row_id in _ids(previous["messages"][:2]))
    index = client.get(url, params={"index": True}).json()
    assert _ids(index["messages"][2:5]) == _ids(previous["messages"])
    assert "context_activity" not in index
    revision = latest["page"]["revision"]
    assert index["revision"] == revision
    assert client.get(url, params={"index": True, "revision": revision}).json() == {
        "ok": True, "revision": revision, "unchanged": True,
    }
    # Append while an older-page cursor is in flight. The response includes
    # the changed tail so a reader cannot construct a mixed transcript.
    _save(sid, [*messages, *_turn(4)])
    repaired = client.get(url, params={
        "turns": 2, "before": latest["page"]["before"], "revision": latest["page"]["revision"],
    }).json()
    assert repaired["page"]["mode"] == "replace"
    assert _ids(repaired["messages"]) == _ids(previous["messages"]) + _ids(latest["messages"]) + ["u-4", "a-4"]
    refreshed = client.get(url, params={"turns": 2, "refresh": latest["page"]["tail"]}).json()
    assert refreshed["page"]["mode"] == "refresh"
    updated = client.get(url, params={"index": True, "revision": revision}).json()
    assert updated["revision"] == refreshed["page"]["revision"] != revision
    assert _ids(updated["messages"])[-2:] == ["u-4", "a-4"]
    assert _ids(refreshed["messages"]) == ["u-2", "a-2", "u-3", "a-3", "u-4", "a-4"]
    # Compaction removes the old prefix. A surviving coverage anchor rebuilds
    # the full loaded span with the new checkpoint and a fresh notice state.
    _save(sid, [*_turn(2), *_turn(3), *_turn(4), *_turn(5), *_turn(6)])
    compacted = client.get(url, params={
        "turns": 2, "refresh": latest["page"]["tail"], "coverage": "u-2",
    }).json()
    assert compacted["page"]["mode"] == "replace" and compacted["page"]["notice"] is None
    assert _ids(compacted["messages"]) == _ids(client.get(url).json()["messages"])


def test_index_revision_includes_tool_body_rewrites_and_empty_checkpoints(client, patch_build_model, tmp_path):
    sid = _session(client, patch_build_model, tmp_path)
    url = f"/api/sessions/{sid}/history"
    empty = client.get(url, params={"turns": 40}).json()["page"]["revision"]
    assert client.get(url, params={"index": True}).json()["revision"] == empty
    _save(sid, _turn(0, "[exit 0]\noriginal body"))
    first = client.get(url, params={"index": True, "revision": empty}).json()
    assert first["revision"] != empty
    _save(sid, _turn(0, "[exit 0]\nrewritten body"))
    page = client.get(url, params={"turns": 40}).json()
    updated = client.get(url, params={"index": True, "revision": first["revision"]}).json()
    assert updated["revision"] == page["page"]["revision"] != first["revision"]
    assert updated["messages"][1]["blocks"][0]["content"] == "[exit 0]\nrewritten body"


@pytest.mark.parametrize("indexed", [True, False])
def test_history_images_opt_in(client, patch_build_model, tmp_path, monkeypatch, indexed):
    import base64
    import io
    import random

    from PIL import Image

    from ginno_runtime import history_images

    monkeypatch.setenv("GINNO_HISTORY_INDEX", "1" if indexed else "0")
    sid = _session(client, patch_build_model, tmp_path)
    url = f"/api/sessions/{sid}/history"
    buf = io.BytesIO()
    Image.frombytes("RGB", (960, 480), random.Random(9).randbytes(960 * 480 * 3)).save(buf, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    _save(sid, [HumanMessage(id="picture", content=[
        {"type": "image_url", "image_url": {"url": data}}, {"type": "text", "text": "after"},
    ]), AIMessage(id="answer", content="ok")])
    headers = {"X-Ginno-Image-Refs": "1"}
    legacy = client.get(url, params={"turns": 40})
    page = client.get(url, params={"turns": 40}, headers=headers)
    search = client.get(url, params={"index": True}, headers=headers)
    assert legacy.json()["messages"][0]["blocks"][0]["url"] == data
    assert len(page.content) < 2500 and len(search.content) < 2500
    assert legacy.json()["page"] == page.json()["page"]
    assert search.json()["revision"] == page.json()["page"]["revision"]
    rev = search.json()["revision"]
    assert client.get(url, params={"index": True, "revision": rev}, headers=headers).json() == {
        "ok": True, "revision": rev, "unchanged": True,
    }
    assert search.json()["messages"][0]["blocks"] == [{"kind": "image"}, {"kind": "text", "text": "after"}]
    block = page.json()["messages"][0]["blocks"][0]
    assert (block["width"], block["height"]) == (960, 480)
    image = "/api" + block["historyImage"]
    assert client.get(image).content == buf.getvalue()
    assert client.get(image + "?edge=8000").status_code == 404
    other = _session(client, patch_build_model, tmp_path)
    _save(other, _turn(1))
    assert client.get(image.replace(sid, other)).status_code == 404
    for size in [256, 640]:
        thumb = client.get(f"{image}?edge={size}")
        assert Image.open(io.BytesIO(thumb.content)).size == (size, size // 2)
    if indexed:
        monkeypatch.setattr(history_images, "_thumbnail", lambda *_: pytest.fail("unexpected regeneration"))
        assert client.get(image + "?edge=640").content == thumb.content
        history_images.clear_memory("default", sid)
        assert client.get(image + "?edge=640").content == thumb.content
    _save(sid, _turn(1))
    assert client.get(image + "?edge=640").status_code == 404
    assert client.get(image).status_code == 404


def test_thumbnail_disk_budget_and_cleanup(isolated_home, monkeypatch):
    from ginno_runtime import history_images as images
    from ginno_runtime.history_index_db import forget

    monkeypatch.setenv("GINNO_HISTORY_INDEX", "1")
    monkeypatch.setattr(images, "_DISK", 8)
    images._disk("p", "a", "one", b"1234")
    images._disk("p", "b", "two", b"abcd")
    assert images._disk("p", "a", "one") == b"1234"
    images._disk("p", "b", "three", b"4567")
    assert images._disk("p", "b", "two") is None
    assert images._disk("p", "a", "one") == b"1234"
    forget("p", "a")
    assert images._disk("p", "a", "one") is None
    assert images._disk("p", "b", "three") == b"4567"


@pytest.mark.parametrize("anchor", [False, True])
def test_preview_preserves_diff_image_mermaid_and_question(client, patch_build_model, tmp_path, anchor):
    sid = _session(client, patch_build_model, tmp_path)
    path = tmp_path / "graph.png"
    path.write_bytes(b"synthetic png")
    marker = encode_images_marker([str(path)])
    diagram = "```mermaid\ngraph TD\n  A --> B\n```"
    _save(sid, [
        HumanMessage(id="user", content="Plot this"),
        AIMessage(id="assistant", content="", tool_calls=[
            {"name": "bash", "args": {"command": "plot"}, "id": "plot"},
            {"name": "edit_file", "args": {"path": "x.py", "old": "a\n", "new": "b\n"}, "id": "edit"},
            {"name": "ask_user", "args": {"question": "Ok?", "options": ["yes", "no"]}, "id": "question"},
        ]),
        ToolMessage(id="plot-result", tool_call_id="plot", content="[exit 0]\nfigure\n" + marker),
        ToolMessage(id="edit-result", tool_call_id="edit", content="Edited."),
        AIMessage(id="last-step", content=diagram,
                  additional_kwargs={"ginno_images": [str(path)]} if anchor else {}),
    ])
    url = f"/api/sessions/{sid}/history"
    result = client.get(url, params={"turns": 1, "target": "edit-result"}).json()
    assert result["page"]["target"] == {"id": "assistant", "block": 1}
    blocks = result["messages"][1]["blocks"]
    assert [block["kind"] for block in blocks] == ["tool", "tool", "question", "text", "image"]
    assert blocks[1]["diff"]["added"] == blocks[1]["diff"]["removed"] == 1
    assert blocks[1]["diff"]["text"] == "" and blocks[3]["text"] == diagram
    assert blocks[4]["fileId"]
    detail = client.get(f"{url}/tools/{blocks[1]['detail']['key']}").json()
    assert detail["content"] == "Edited." and "-a\n+b" in detail["diff"]["text"]
    assert "ginno-images" not in client.get(f"{url}/tools/{blocks[0]['detail']['key']}").json()["content"]


def test_search_revision_hit_skips_snapshot_and_projection(client, patch_build_model, tmp_path, monkeypatch):
    from ginno_runtime.api.sessions import meta

    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, _turn(0, "tool body"))
    url = f"/api/sessions/{sid}/history"
    rev = client.get(url, params={"index": True}).json()["revision"]
    monkeypatch.setattr(meta, "_history_snapshot", lambda *_: pytest.fail("checkpoint read"))
    monkeypatch.setattr(meta, "_messages_to_ui", lambda *_: pytest.fail("full projection"))
    assert client.get(url, params={"index": True, "revision": rev}).json() == {
        "ok": True, "revision": rev, "unchanged": True,
    }


def test_search_revision_invalidates_external_changes(client, patch_build_model, tmp_path):
    from ginno_runtime import paths, session_meta

    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, _turn(0))
    url = f"/api/sessions/{sid}/history"
    rev = client.get(url, params={"index": True}).json()["revision"]
    turns = paths.session_files_dir("default", sid) / "turns.jsonl"
    turns.write_text('{"message_id":"a-0","elapsed_s":4}\n')
    result = client.get(url, params={"index": True, "revision": rev}).json()
    assert result["revision"] != rev
    assert any(b["kind"] == "turn_meta" for b in result["messages"][-1]["blocks"])
    session_meta._session_meta_patch("default", sid, {"last_error": {"message": "failed"}})
    changed = client.get(url, params={"index": True, "revision": result["revision"]}).json()
    assert changed["last_error"]["message"] == "failed"


@pytest.mark.parametrize("case", ["live", "disabled", "relay", "workflow", "generated", "unstable"])
def test_search_revision_falls_back(client, patch_build_model, tmp_path, monkeypatch, case):
    from ginno_runtime.api.sessions import find_revision, meta
    from ginno_runtime.worker_bus import question_sync

    sid = _session(client, patch_build_model, tmp_path)
    messages = _turn(0, "ok")
    if case == "workflow":
        messages[1].tool_calls[0]["name"] = "workflow_run"
    if case == "generated":
        messages[-1].additional_kwargs["ginno_images"] = [str(tmp_path / "missing.png")]
    _save(sid, messages)
    url = f"/api/sessions/{sid}/history"
    real = meta._history_snapshot
    calls = []

    async def snapshot(key):
        calls.append(key)
        return await real(key)

    monkeypatch.setattr(meta, "_history_snapshot", snapshot)
    real_stamp = find_revision.stamp
    if case == "unstable":
        monkeypatch.setattr(find_revision, "stamp", lambda *args: "changed" if calls else real_stamp(*args))
    rev = client.get(url, params={"index": True}).json()["revision"]
    if case == "live":
        monkeypatch.setitem(find_revision._RUNNING_TURNS, sid, "running")
    if case == "disabled":
        monkeypatch.setenv("GINNO_HISTORY_INDEX", "0")
    if case == "relay":
        async def reconcile(_sid):
            return True
        monkeypatch.setattr(question_sync, "reconcile_on_read", reconcile)
    monkeypatch.setattr(find_revision, "stamp", real_stamp)
    assert client.get(url, params={"index": True, "revision": rev}).json()["unchanged"]
    assert calls == [sid, sid]


def test_search_revision_lru_and_project_isolation(monkeypatch):
    from collections import OrderedDict

    from ginno_runtime.api.sessions import find_revision as cache

    monkeypatch.setattr(cache, "_cache", OrderedDict())
    monkeypatch.setattr(cache, "_LIMIT", 2)
    monkeypatch.setattr(cache, "stamp", lambda *_: "source")
    cache.remember("a", "sid", "source", "v1")
    assert not cache.matches("b", "sid", "source", "v1")
    cache.remember("b", "sid", "source", "v2")
    assert cache.matches("a", "sid", "source", "v1")
    cache.remember("a", "other", "source", "v3")
    assert not cache.matches("b", "sid", "source", "v2")
    assert cache.matches("a", "sid", "source", "v1")


def test_search_rewrite_during_projection(client, patch_build_model, tmp_path, monkeypatch):
    from ginno_runtime.api.sessions import meta

    sid = _session(client, patch_build_model, tmp_path)
    _save(sid, _turn(0, "original"))
    url = f"/api/sessions/{sid}/history"
    real = meta._messages_to_ui

    def project(*args, **kwargs):
        rows = real(*args, **kwargs)
        _save(sid, _turn(0, "replaced"))
        return rows

    with monkeypatch.context() as scoped:
        scoped.setattr(meta, "_messages_to_ui", project)
        rev = client.get(url, params={"index": True}).json()["revision"]
    changed = client.get(url, params={"index": True, "revision": rev}).json()
    assert changed["revision"] != rev
    assert changed["messages"][1]["blocks"][0]["content"] == "replaced"
