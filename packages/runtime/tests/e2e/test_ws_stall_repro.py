"""Reproduction + root-cause probe for "long task hangs / tool status disappears".

Observed in the wild:
  (A) client's 45s watchdog self-disconnect during a silent stretch;
  (B) gateway/SDK read stall (~600s): server emits nothing, no tool events,
      turn "hangs" (the 7m49s turn).

We reproduce a *gateway-style async stall* with ``StallModel``: stream one token,
``await asyncio.sleep(STALL_S)`` (an async wait that YIELDS the event loop —
exactly like a stuck network read; NOT a blocking time.sleep, which would starve
the keepalive task), then stream another token.

Starlette's TestClient WS has no timeout-read API, so we drain frames in a
background thread (receive_json blocks in the portal thread) into a queue the
main thread reads WITH A TIMEOUT. That lets us SEE what the server emits during
the silent stall window.

What the result proves (the diagnosis):
  * keepalive frames DO flow during the async stall  -> server keepalive works,
    so the client 45s watchdog (mode A) would NOT fire;
  * yet the turn still takes the FULL stall duration -> keepalive alone does NOT
    cure a gateway stall (mode B); the server needs a model read-timeout to fail
    fast instead of waiting the whole stall.
  (Note: a *blocking* stall, e.g. a sync tool doing time.sleep, would ALSO starve
  keepalive — a separate footgun; this test uses the async stall that matches a
  stuck gateway.)
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from typing import Any, AsyncIterator

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk

from ginno_runtime import jsonx as json
from ginno_runtime import server
from ginno_runtime import server as server_mod

pytestmark = pytest.mark.e2e

STALL_S = 20  # > keepalive interval (15s) so >=1 keepalive fires during the stall


class StallModel(BaseChatModel):
    """Async-stall model: token -> async sleep (gateway hang) -> token."""

    @property
    def _llm_type(self) -> str:
        return "stall"

    def bind_tools(self, *a, **k):
        return self

    async def _astream(self, *a, **k) -> AsyncIterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content="before-stall "))
        await asyncio.sleep(STALL_S)  # yields the loop -> keepalive can run
        yield ChatGenerationChunk(message=AIMessageChunk(content="after-stall"))

    def _stream(self, *a, **k):  # pragma: no cover - sync fallback
        yield ChatGenerationChunk(message=AIMessageChunk(content="x"))

    def _generate(self, *a, **k):
        return ChatGeneration(message=AIMessage(content="x"))


def _drain(ws, q: queue.Queue, stop: threading.Event):
    while not stop.is_set():
        try:
            q.put(ws.receive_json())
        except Exception:
            q.put(None)
            return


def _run_and_collect(client, sid):
    """Invoke + collect timestamped frames via a background reader thread."""
    frames: list[tuple[float, str]] = []
    with client.websocket_connect(f"/api/ws/sessions/{sid}") as ws:
        q: queue.Queue = queue.Queue()
        stop = threading.Event()
        rdr = threading.Thread(target=_drain, args=(ws, q, stop), daemon=True)
        rdr.start()
        ws.send_json({"type": "invoke", "message": "go", "turn_id": "stall-probe"})
        t0 = time.time()
        try:
            while time.time() - t0 < STALL_S + 15:
                try:
                    ev = q.get(timeout=3)
                except queue.Empty:
                    continue
                if ev is None:
                    break
                frames.append((time.time() - t0, ev.get("event")))
                if ev.get("event") in ("message.end", "error"):
                    break
        finally:
            stop.set()
    return frames


def test_keepalive_flows_during_stall(client, patch_build_model, monkeypatch):
    """Mode-A protection: with the stall watchdog disabled (set above the stall),
    keepalive frames MUST flow during the silent stall, so the client's 45s
    watchdog would NOT fire."""
    patch_build_model(StallModel())
    monkeypatch.setattr("ginno_runtime.api.stream.CHUNK_TIMEOUT_S", STALL_S + 30)  # watchdog off
    sid = client.post(
        "/api/sessions", json={"project_slug": "default", "workspace": "/tmp/wf-ws"}
    ).json()["id"]
    kinds = [(round(t, 1), k) for t, k in _run_and_collect(client, sid)]
    keepalives = [t for t, k in kinds if k == "keepalive"]
    token_times = [t for t, k in kinds if k == "token.delta"]
    end = [t for t, k in kinds if k in ("message.end", "error")]
    assert keepalives, f"no keepalive during stall; frames={kinds}"
    assert any(13 < t < STALL_S + 2 for t in keepalives), f"keepalive not in stall window: {keepalives}"
    assert token_times and token_times[0] < 3, f"first token not immediate: {token_times}"
    # without the watchdog the turn waits out the whole stall (proves keepalive
    # alone does NOT cure a gateway stall -> we need the watchdog too)
    assert end and end[0] >= STALL_S - 1, f"turn did not wait out the stall: {end}"


def test_stall_watchdog_fails_fast(client, patch_build_model, monkeypatch):
    """Mode-B fix: the per-chunk stall watchdog aborts a silent stall FAST with an
    `error` event, instead of the SDK's ~600s hang (the 7m49s symptom).
    Auto-retry is disabled here to isolate the watchdog; retry is covered by
    test_stall_auto_retry_recovers below."""
    patch_build_model(StallModel())
    monkeypatch.setattr("ginno_runtime.api.stream.CHUNK_TIMEOUT_S", 3.0)  # fires during the 20s stall
    monkeypatch.setattr("ginno_runtime.api.stream.AUTO_RETRY_MAX", 0)  # watchdog only
    sid = client.post(
        "/api/sessions", json={"project_slug": "default", "workspace": "/tmp/wf-ws"}
    ).json()["id"]
    kinds = [(round(t, 1), k) for t, k in _run_and_collect(client, sid)]
    end = [(t, k) for t, k in kinds if k in ("message.end", "error")]
    token_times = [t for t, k in kinds if k == "token.delta"]
    assert end, f"turn never terminated; frames={kinds}"
    end_t, end_k = end[0]
    assert end_k == "error", f"stall should surface an error, got {end_k}; frames={kinds}"
    assert end_t < 12, f"turn hung {end_t}s (watchdog did not fire); frames={kinds}"
    assert token_times and token_times[0] < 3, f"first token not immediate: {token_times}"


def test_tool_heartbeat_prevents_false_stall(
    client, patch_build_model, monkeypatch, isolated_home
):
    """长工具不得被 stall 看门狗误杀（2026-10-13 修复，方案 A）。

    复现口径：工具执行期间图流零 chunk（messages 只在 LLM 流式时吐字、
    updates 只在节点完成时发），看门狗按墙钟计——sleep 8 的 bash 在
    CHUNK_TIMEOUT_S=3s 下修复前 3 秒即误判「模型流断流」。修复后
    tools_node 每 0.5s 发 custom 心跳续命，turn 正常跑完（真断流——
    无 LLM 输出且无工具在跑——仍由 watchdog 照杀，见上一个测试）。"""
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

    sp = isolated_home / "settings.json"
    s_ = json.loads(sp.read_text()) if sp.exists() else {}
    # 决策序 deny→ask→allow：默认种子里 ask=["Bash(*)"] 会压过 allow——
    # 整块替换，把 ask 清空（本测试只关心看门狗，不测权限）。
    s_["permissions"] = {"allow": ["bash"], "ask": [], "deny": []}
    sp.write_text(json.dumps(s_))
    model = ScriptedChatModel(
        scripts=[
            script(tool_calls=[script_tool_call("bash", {"command": "sleep 8"})]),
            script(text="survived"),
        ]
    )
    patch_build_model(model)
    monkeypatch.setattr("ginno_runtime.api.stream.CHUNK_TIMEOUT_S", 3.0)
    monkeypatch.setattr("ginno_runtime.graph.TOOL_HEARTBEAT_S", 0.5)
    sid = client.post(
        "/api/sessions", json={"project_slug": "default", "workspace": "/tmp/wf-ws"}
    ).json()["id"]
    kinds = [(round(t, 1), k) for t, k in _run_and_collect(client, sid)]
    end = [(t, k) for t, k in kinds if k in ("message.end", "error")]
    assert end, f"turn never terminated; frames={kinds}"
    assert end[0][1] == "message.end", f"false stall killed the turn: {kinds}"
    # 工具真跑了 8s（若心跳缺席，3s 处就该 error）
    assert end[0][0] >= 7.5, f"turn ended too early — did the tool run? {kinds}"


class StallOnceModel(BaseChatModel):
    """Gateway-style stall on the FIRST call only; healthy afterwards.

    Reproduces the 2026-09-29 incident shape: a transient provider/network
    failure mid-turn that a checkpoint retry rides through.
    """

    calls: int = 0
    fail_in_band: bool = False

    @property
    def _llm_type(self) -> str:
        return "stall-once"

    def bind_tools(self, *a, **k):
        return self

    async def _astream(self, *a, **k) -> AsyncIterator[ChatGenerationChunk]:
        self.calls += 1
        if self.calls == 1:
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial "))
            if self.fail_in_band:
                raise ValueError("ResponseError(code='server_error', message='ChatGPT: connection lost mid-reply (unexpected EOF)')")
            await asyncio.sleep(30)  # abandoned by the watchdog; yields the loop
            yield ChatGenerationChunk(message=AIMessageChunk(content="never"))
        yield ChatGenerationChunk(message=AIMessageChunk(content="recovered"))

    def _stream(self, *a, **k):  # pragma: no cover - sync fallback
        yield ChatGenerationChunk(message=AIMessageChunk(content="x"))

    def _generate(self, *a, **k):
        return ChatGeneration(message=AIMessage(content="recovered"))


@pytest.mark.parametrize("fail_in_band", [False, True], ids=["watchdog", "responses-server-error"])
def test_stall_auto_retry_recovers(client, patch_build_model, monkeypatch, fail_in_band):
    """Transient stall -> automatic checkpoint retry with backoff -> turn
    COMPLETES without ever surfacing an error card (2026-09-29 incident:
    SSL bad-record-mac + 180s prefill stall killed a healthy turn twice)."""
    model = StallOnceModel(fail_in_band=fail_in_band)
    patch_build_model(model)
    monkeypatch.setattr("ginno_runtime.api.stream.CHUNK_TIMEOUT_S", 2.0)
    monkeypatch.setattr("ginno_runtime.api.stream.AUTO_RETRY_BACKOFF_S", (0.3, 0.6))
    sid = client.post(
        "/api/sessions", json={"project_slug": "default", "workspace": "/tmp/wf-ws"}
    ).json()["id"]
    kinds = [(round(t, 1), k) for t, k in _run_and_collect(client, sid)]
    events = [k for _, k in kinds]
    assert "error" not in events, f"auto-retry should have recovered; frames={kinds}"
    assert "notice" in events, f"no retry notice emitted; frames={kinds}"
    assert "message.end" in events, f"turn never completed; frames={kinds}"
    # order: stall -> notice -> retry -> completion
    assert events.index("notice") < events.index("message.end")
    assert model.calls >= 2, f"model was not re-invoked after the stall (calls={model.calls})"
