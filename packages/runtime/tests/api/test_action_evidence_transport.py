"""Real graph, checkpoint, WebSocket and history projection. No browser required."""
import pytest

from ginno_runtime.testing.fake_model import script, script_tool_call

pytestmark = pytest.mark.api


def test_action_stream_and_history(client, create_session, ws_conv):
    sid = create_session([
        script(tool_calls=[script_tool_call("write_file", {"path": "report.txt", "content": "first"}, "write-1")]),
        script(tool_calls=[script_tool_call("edit_file", {"path": "report.txt", "old": "first", "new": "second"}, "edit-2")]),
        script(text="finished"),
    ])
    with ws_conv(sid) as conv:
        conv.invoke("Write and edit the test report")
        events = []
        for _ in range(3):
            events.extend(conv.recv_until("permission.request", "message.end", "error"))
            if events[-1]["event"] != "permission.request":
                break
            conv.respond_permission("allow")
        assert events[-1]["event"] == "message.end", events
    ends = [item for item in events if item["event"] == "tool.end"]
    verified = {"dispatched": True, "verified": True, "code": "VERIFIED"}
    assert [item.get("evidence") for item in ends] == [verified, verified], ends
    assert [item["id"] for item in ends] == ["write-1", "edit-2"]
    assert sum(item["event"] == "code.changed" for item in events) == 2
    assert sum(item["event"] == "permission.request" for item in events) == 2
    history = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    tools = [block for row in history for block in row["blocks"] if block["kind"] == "tool"]
    assert [(b["id"], b.get("evidence")) for b in tools] == [(e["id"], verified) for e in ends]
    assert tools[1]["diff"]["path"] == "report.txt"
    assert [e.get("diff") for e in ends] == [b["diff"] for b in tools]
    assert ends[0]["diff"]["text"].splitlines()[3:] == ["+first"]
    assert ends[1]["diff"]["text"].splitlines()[3:] == ["-first", "+second"]
    # tool content 现在自带回执 diff（"edited <path> (1 replacement) … @@ -1 +1 @@"），
    # 展示用 diff 仍由上面独立的 ``diff`` 字段承载（UI 渲染它，不解析 content）。
    assert ends[1]["content"].startswith("edited ") and "@@ -1 +1 @@" in ends[1]["content"]
    assert tools[1]["content"].startswith("edited ") and "-first\n+second" in tools[1]["content"]


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_no_preview_for_missing_or_denied_edit(client, create_session, ws_conv, decision):
    sid = create_session([
        script(tool_calls=[script_tool_call("edit_file", {"path": "missing.txt", "old": "a", "new": "b"})]),
        script(text="finished"),
    ])
    with ws_conv(sid) as conv:
        conv.invoke("Edit the missing file")
        assert conv.recv_until("permission.request", "error")[-1]["event"] == "permission.request"
        conv.respond_permission(decision)
        events = conv.recv_until("message.end", "error")
        assert events[-1]["event"] == "message.end"
    end, = [e for e in events if e["event"] == "tool.end"]
    history = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    block, = [b for row in history for b in row["blocks"] if b["kind"] == "tool"]
    assert block["id"] == end["id"]
    for result in (end, block):
        assert "diff" not in result
        if decision == "deny":
            assert result["failed"] is True and "evidence" not in result
        else:
            assert result["evidence"] == {"code": "REJECTED", "dispatched": False, "verified": None}
