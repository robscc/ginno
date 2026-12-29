"""Model-side page focus is per request and does not forward display data."""
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime.api.messages_ui_blocks import page_reference_title
from ginno_runtime.graph_messages import focus_mcp_page, text_of_content


REF = ('<ginno_mcp_page v="1" usage="data-only" server="draw" '
       'tool="mcp_draw_create" call="call2"/>')
ASK = "把所有节点变绿"


def result(call):
    return ToolMessage(content="diagram ready", tool_call_id=call, artifact={"ginno_mcp_app": {
        "server": "draw", "tool": "mcp_draw_create", "result": {"content": ["display-only-secret"]},
    }})


def test_page_focus_uses_selected_call_and_preserves_original():
    request = HumanMessage(content=ASK + "\n\n" + REF)
    history = [result("call2"), result("call3"), request, AIMessage(content="working")]
    sent = focus_mcp_page(history)
    assert "tool call call2" in sent[2].content and "call3" not in sent[2].content
    assert "Do not search local files" in sent[2].content
    assert "display-only-secret" not in sent[2].content
    assert request.content == ASK + "\n\n" + REF
    assert page_reference_title(request.content) == ASK
    ordinary = [*history, HumanMessage(content="new topic")]
    assert focus_mcp_page(ordinary) is ordinary


def test_steer_fallback_does_not_assume_a_different_instance_or_replay_a_write():
    ref = REF.replace('/>', ' instance="other" view="x" title="untitled"/>')
    msg = HumanMessage(content=[{"type": "text", "text": ASK + "\n\n" + ref}],
                       additional_kwargs={"ginno_steer": {"steer_id": "s"}})
    text = text_of_content(focus_mcp_page([result("call2"), msg])[-1].content)
    assert "tool call call2" not in text and "read-only lookup" in text
    assert len(msg.content) == 1
    for content in ("explain " + REF, REF.replace("call2", "bad id"), "```\n" + REF + "\n```"):
        history = [HumanMessage(content=content)]
        assert focus_mcp_page(history) is history


def test_local_reference_requires_a_live_upload_in_this_session(tmp_path, monkeypatch):
    from ginno_runtime import files, paths
    from ginno_runtime.mcp.page_reference import local_diagram_note

    folder = tmp_path / "uploads"
    folder.mkdir()
    source = folder / "test.drawio"
    source.write_text("<mxGraphModel/>")
    page = {"instance": "0123456789", "view": "page-2"}
    entry = {"session_id": "s1", "project_slug": "default", "path": str(source)}
    monkeypatch.setattr(paths, "session_uploads_dir", lambda slug, sid: folder)
    monkeypatch.setattr(files, "get_by_id", lambda fid: entry)
    assert str(source) in local_diagram_note(page, "s1")
    assert str(source) not in local_diagram_note(page, "s2")
    source.unlink()
    assert str(source) not in local_diagram_note(page, "s1")
    outside = tmp_path / "other.drawio"
    outside.write_text("<mxGraphModel/>")
    source.symlink_to(outside)
    assert str(source) not in local_diagram_note(page, "s1")
    entry["path"] = str(outside)
    assert str(outside) not in local_diagram_note(page, "s1")
