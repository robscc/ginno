"""Real graph, checkpoint, WebSocket and history projection. No browser required."""
import pytest

from ginno_runtime.testing.fake_model import script, script_tool_call

pytestmark = pytest.mark.api


def test_action_stream_and_history(client, create_session, ws_conv):
    sid = create_session([
        script(tool_calls=[script_tool_call("write_file", {"path": "report.txt", "content": "first"})]),
        script(tool_calls=[script_tool_call("edit_file", {"path": "report.txt", "old": "first", "new": "second"})]),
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
    assert len({item["id"] for item in ends}) == 2
    assert sum(item["event"] == "code.changed" for item in events) == 2
    assert sum(item["event"] == "permission.request" for item in events) == 2
    history = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    tools = [block for row in history for block in row["blocks"] if block["kind"] == "tool"]
    assert [(b["id"], b.get("evidence")) for b in tools] == [(e["id"], verified) for e in ends]
    assert tools[1]["diff"]["path"] == "report.txt"
