"""P11-03 D5 回归：常规运行日志不得包含用户消息正文。

合成唯一标记驱动真实 WS 路径（invoke → turn_start → steer），用 caplog 断言
标记在所有日志记录中出现 0 次，同时必要的 ID/长度字段仍保留——保证既不泄露，
也不丢掉错误定位所需的结构化字段。
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import re

import pytest
from conftest import event_names, events_of

from conftest import as_fake_model
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e

MARK = "LEAKPROBE-7f3a9c1d-用户正文不得入日志"


def _log_text(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _records(caplog, prefix: str):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def test_invoke_and_turn_start_logs_omit_user_text(create_session, ws_conv, caplog):
    caplog.set_level("INFO")
    sid = create_session([script(text="ok")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(MARK)
        events = conv.recv_until("message.end", "error")
    assert "message.end" in event_names(events)
    assert MARK not in _log_text(caplog)
    # 文件级：真实 sidecar.log（隔离 GINNO_HOME）同样不得含标记
    from ginno_runtime import server_shared

    server_shared._ensure_turn_log()
    log = pathlib.Path(os.environ["GINNO_HOME"]) / "logs" / "sidecar.log"
    if log.exists():
        assert MARK not in log.read_text(errors="replace")

    invoke = [m for m in _records(caplog, "invoke ") if f"session={sid}" in m]
    assert invoke, "invoke 行必须保留（错误定位依赖它）"
    assert re.search(rf"session={sid} turn=\S+ agent=dev imgs=0 text_len={len(MARK)}$", invoke[-1])

    starts = [m for m in _records(caplog, "turn_start ") if f"session={sid}" in m]
    assert starts
    assert re.search(rf"session={sid} turn=\S+ agent=dev text_len={len(MARK)}$", starts[-1])


def test_steer_logs_omit_user_text(create_session, ws_conv, caplog):
    caplog.set_level("INFO")
    # 两段脚本：首段发一个工具调用以保持 turn 存活，steer 合并后由第二段收尾
    from ginno_runtime.testing.fake_model import script_tool_call

    model = [
        script(tool_calls=[script_tool_call("read_file", {"path": "a.txt"})]),
        script(text="done"),
    ]
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("start")
        conv.recv_until("tool.start", "message.end")
        conv.send({"type": "steer", "steer_id": "st-leakprobe", "message": MARK})
        events = conv.recv_until("message.end", "error")
    assert MARK not in _log_text(caplog)
    queued = [m for m in _records(caplog, "steer_queued ") if f"session={sid}" in m]
    assert queued, "steer_queued 行必须保留"
    assert re.search(rf"text_len={len(MARK)}$", queued[-1])


def test_title_log_omits_derived_title(monkeypatch):
    """标题由用户输入派生——旁路日志同样不得写入正文。"""
    import logging

    from ginno_runtime import title_gen

    recs: list[str] = []

    class _Cap:
        def info(self, msg, *a, **k):
            recs.append(msg % a if a else msg)

    monkeypatch.setattr(title_gen, "_log", _Cap())
    meta = {
        "title_llm_pending": True,
        "title_seed": "seed",
        "title_assistant": "a",
        "provider": "p",
        "model": "m",
    }
    monkeypatch.setattr(title_gen, "_find_meta", lambda sid: (dict(meta), "/dev/null"))
    monkeypatch.setattr(title_gen, "_session_meta_patch", lambda *a, **k: True)
    monkeypatch.setattr(title_gen, "_push_session_event", _noop_async)
    monkeypatch.setattr(title_gen, "build_model", lambda *a, **k: _FakeTitleModel(MARK))
    import ginno_runtime.usage as usage_mod

    monkeypatch.setattr(usage_mod, "record_message", lambda *a, **k: None)
    asyncio.run(title_gen.maybe_llm_title("s1", "turn1"))

    applied = [m for m in recs if m.startswith("title_llm session=s1 status=applied")]
    assert applied, "applied 行必须保留"
    assert re.search(r"status=applied title_len=\d+$", applied[-1])
    assert MARK not in "\n".join(recs)


class _FakeTitleModel:
    def __init__(self, text):
        self._text = text

    async def ainvoke(self, msgs):
        class _R:
            content = self._text

        return _R()


async def _noop_async(*a, **k):
    return None


def test_session_create_log_omits_user_title(client, isolated_home, caplog, patch_build_model):
    """用户自拟标题属用户内容；session_create 行只记 title_len。"""
    caplog.set_level("INFO")
    patch_build_model(as_fake_model([script(text="ok")]))
    ws = isolated_home / "ws"
    ws.mkdir(exist_ok=True)
    r = client.post(
        "/api/sessions",
        json={"title": MARK, "agent_id": "dev", "project_slug": "default", "workspace": str(ws)},
    )
    assert r.status_code == 200, r.text
    creates = [m for m in _records(caplog, "session_create ")]
    assert creates, "session_create 行必须保留"
    assert f"title_len={len(MARK)}" in creates[-1]
    assert MARK not in _log_text(caplog)


def test_client_diag_does_not_log_private_detail(caplog, create_session, ws_conv):
    sid = create_session([script(text="ok")], agent_id="dev")
    with ws_conv(sid) as conv:
        for kind in ("bubble_turn_mismatch", MARK):
            conv.send({"type": "client_diag", "diag_kind": kind,
                       "detail": {"head": MARK, "event": "text", "file": f"/tmp/{MARK}"}})
        conv.send({"type": "ping"})
        assert "pong" in event_names(conv.recv_until("pong", "error"))
    rows = _records(caplog, "client_diag ")
    assert len(rows) == 2
    assert "bubble_turn_mismatch" in rows[0]
    assert MARK not in _log_text(caplog)


@pytest.mark.asyncio
async def test_search_urls_stay_in_result_not_telemetry(caplog, isolated_home, monkeypatch):
    from types import SimpleNamespace
    from ginno_runtime.api.stream import narration

    caplog.set_level("INFO")
    url = "https://example.org/?q=" + MARK
    group = {"name": "web_search", "tool_id": "t", "query": MARK,
             "hits": [{"url": url, "title": MARK, "content": MARK}]}
    monkeypatch.setattr(narration.server_tools, "glm_server_search_groups", lambda _: [group])
    messages = []

    async def send(event):
        messages.append(event)

    await narration._emit_glm_server_search(send, lambda k, v: (k, v), "sess", "turn",
                                            SimpleNamespace(content=[]), set())
    assert MARK in str(messages)
    assert "server_search session=sess turn=turn hits=1" in caplog.text
    assert MARK not in _log_text(caplog)
