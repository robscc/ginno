"""E2E: experimental offload of oversized tool output over the real WS flow."""

from __future__ import annotations

import pytest
from conftest import events_of, script, script_tool_call

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.tool_offload import OFFLOAD_DIR, OFFLOAD_MARKER_EN
from ginno_runtime.truncation import TRUNCATION_MARKER_EN

pytestmark = pytest.mark.e2e

BIG = "HEAD-MARK\n" + "".join(f"line-{i:04d}\n" for i in range(1500)) + "TAIL-MARK\n"


def _settings_context(home, **overrides):
    sp = home / "settings.json"
    s = json.loads(sp.read_text()) if sp.exists() else {}
    s.setdefault("context", {}).update({"tool_output_max_chars": 2000, "tool_output_offload": "spill"}, **overrides)
    sp.write_text(json.dumps(s))


def _tool_output(create_session):
    return create_session(
        [
            script(tool_calls=[script_tool_call("read_file", {"path": "big.txt"})]),
            script(tool_calls=[script_tool_call("read_file", {"path": "small.txt"})]),
            script(text="读完了。"),
        ],
        agent_id="dev",
    )


def _run(sid, ws_conv, client):
    files = paths.session_files_dir("default", sid)
    (files / "big.txt").write_text(BIG, encoding="utf-8")
    (files / "small.txt").write_text("just a line", encoding="utf-8")
    with ws_conv(sid) as conv:
        conv.invoke("Read the big file")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "message.end") and not events_of(events, "error")
    history = client.get(f"/api/sessions/{sid}/history").json().get("messages", [])
    return files, json.dumps(history, ensure_ascii=False)


def test_oversized_output_is_saved_and_the_middle_leaves_history(create_session, ws_conv, client, isolated_home):
    _settings_context(isolated_home)
    files, texts = _run(_tool_output(create_session), ws_conv, client)

    assert OFFLOAD_MARKER_EN in texts and TRUNCATION_MARKER_EN not in texts
    assert "HEAD-MARK" in texts and "TAIL-MARK" in texts
    assert "line-0750" not in texts and "just a line" in texts
    [saved] = (files / OFFLOAD_DIR).iterdir()
    assert saved.read_text(encoding="utf-8") == BIG
    assert saved.name in texts


def test_switch_off_keeps_the_plain_truncation(create_session, ws_conv, client, isolated_home):
    _settings_context(isolated_home, tool_output_offload="off")
    files, texts = _run(_tool_output(create_session), ws_conv, client)

    assert TRUNCATION_MARKER_EN in texts and OFFLOAD_MARKER_EN not in texts
    assert not (files / OFFLOAD_DIR).exists()
