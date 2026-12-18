"""Instincts L2（prefilter、observer 位点、判定与后台调度）单测。"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ginno_runtime.instincts import observe
from ginno_runtime.instincts.store import observations_path
from ginno_runtime.instincts import observer as obs_mod
from ginno_runtime.instincts.prefilter import correction_reason

pytestmark = pytest.mark.unit


@pytest.fixture
def isolated_l2(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    # P12：本能按智能体隔离——观察流/位点都在 agents/dev/instincts 下。
    from ginno_runtime.agents.registry import create_agent

    create_agent({"id": "dev", "name": "Dev"})
    return isolated_home


def _enable_observer(monkeypatch):
    monkeypatch.setattr(
        "ginno_runtime.instincts.types._read_settings",
        lambda: {"instincts": {"observer_model": "mock"}},
    )


def _fake_model(monkeypatch, payload: dict):
    class R:
        content = json.dumps(payload)
    class M:
        async def ainvoke(self, msgs):
            return R()
    monkeypatch.setattr(obs_mod, "build_model", lambda p, m=None: M())
    monkeypatch.setattr(obs_mod.usage_mod, "record_message", lambda *a, **k: None)


def test_prefilter_correction_words_and_after_deny():
    assert correction_reason("不对，应该用 B 方案", []) == "correction-word"
    assert correction_reason("please stop and undo", []) == "correction-word"
    assert correction_reason("帮我继续", [{"type": "tool_denied", "tool": "bash"}]) == "after-deny"
    assert correction_reason("帮我继续", []) is None
    assert correction_reason("", []) is None


def test_capture_correction_signal_after_deny(isolated_l2):
    observe({"agent_id": "dev", "type": "tool_denied", "tool": "bash", "args_repr": "rm x",
             "project": "demo"})
    assert obs_mod.capture_correction_signal("不对，换个思路", "dev", "s1") is True
    lines = observations_path("dev").read_text().strip().splitlines()
    ev = json.loads(lines[-1])
    assert ev["type"] == "user_correction"
    assert ev["reason"] == "correction-word"
    assert "tool bash" in ev["before"]


async def test_observer_correction_threshold_and_model_error(isolated_l2):
    """分型门槛（P0）：纠偏 ≥3 即触发（不再共用 20）；无 provider →
    model-error 且位点不前进（配置修好可重试，不再静默跳过）。"""
    r = await obs_mod.run_observer("dev")
    assert r["skipped"] == "no-observations"
    for _ in range(2):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "x", "after": "y"})
    r2 = await obs_mod.run_observer("dev")
    assert r2["skipped"] == "few-observations"  # 2 < 纠偏门槛 3
    observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
             "before": "x", "after": "y"})
    r3 = await obs_mod.run_observer("dev")
    assert r3["skipped"] == "model-error"  # 隔离环境无默认 provider
    assert obs_mod._load_state("dev")["offset"] == 0


async def test_observer_follows_main_model_when_unset(isolated_l2, monkeypatch):
    """observer_model 空 = 跟随主模型（设计 §10.1 语义，2026-11-15 恢复）。"""
    monkeypatch.setattr(
        "ginno_runtime.providers.get_default_provider", lambda *a, **k: "main-prov"
    )
    seen = {}

    class R:
        content = json.dumps({"is_rule": True, "trigger": "派发任务前",
                              "behavior": "先确认范围", "domain": "workflow",
                              "scope": "global"})

    class M:
        async def ainvoke(self, msgs):
            return R()

    def fake_build(p, m=None):
        seen["prov"] = p
        return M()

    monkeypatch.setattr(obs_mod, "build_model", fake_build)
    monkeypatch.setattr(obs_mod.usage_mod, "record_message", lambda *a, **k: None)
    for _ in range(3):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "b", "after": "a"})
    r = await obs_mod.run_observer("dev")
    assert r["ok"] and r["created"] == 1
    assert seen["prov"] == "main-prov"


async def test_observer_force_bypasses_throttle(isolated_l2, monkeypatch):
    _enable_observer(monkeypatch)
    _fake_model(monkeypatch, {
        "is_rule": True, "trigger": "force 触发", "behavior": "force 行为",
        "domain": "workflow", "scope": "project",
    })
    observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
             "before": "b", "after": "a", "project": "demo"})
    r = await obs_mod.run_observer("dev")
    assert r["skipped"] == "few-observations"  # 1 < 3
    r2 = await obs_mod.run_observer("dev", force=True)
    assert r2["ok"] and r2["created"] == 1
    # 成功后节流窗口内再跑 → gap；force 仍可跳过
    for _ in range(3):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "b", "after": "a", "project": "demo"})
    r3 = await obs_mod.run_observer("dev")
    assert r3["skipped"] == "gap"
    r4 = await obs_mod.run_observer("dev", force=True)
    assert r4["ok"]


def test_prefilter_skips_system_injected():
    """子代理 brief/结果回注/长角色 prompt 不是用户纠偏（P0 降噪）。"""
    from ginno_runtime.instincts.prefilter import is_system_injected

    brief = "你是实现型子代理：在 goal 约定的范围内直接改代码。" + "边界纪律：不要碰范围外文件。" * 20
    assert is_system_injected(brief)
    assert correction_reason(brief, []) is None
    result_block = '<ginno_subagent_result session="s">不要改文件</ginno_subagent_result>'
    assert correction_reason(result_block, []) is None
    # worker 回注 / 任务状态回注同口径（2026-11-15 真实观察流里发现的形态）
    assert correction_reason('<ginno_worker_assign from="x">不要停</ginno_worker_assign>', []) is None
    assert correction_reason('[task stopped by user] "build" (t_1) after 3s', []) is None
    # 真实用户纠偏不受影响
    assert correction_reason("后续不要帮我决定了", []) == "correction-word"


async def test_capture_correction_signal_skips_subagent_brief(isolated_l2):
    brief = "你是实现型子代理：直接改代码。" + "不要碰范围外文件。" * 30
    assert obs_mod.capture_correction_signal(brief, "dev", "s1") is False


async def test_observer_skips_system_injected_observations(isolated_l2, monkeypatch):
    """存量噪声观察不喂 LLM（捕获侧漏过的，分析侧同口径兜底）。"""
    _enable_observer(monkeypatch)
    calls = []

    class R:
        content = json.dumps({"is_rule": True, "trigger": "t", "behavior": "b"})

    class M:
        async def ainvoke(self, msgs):
            calls.append(1)
            return R()

    monkeypatch.setattr(obs_mod, "build_model", lambda p, m=None: M())
    monkeypatch.setattr(obs_mod.usage_mod, "record_message", lambda *a, **k: None)
    for _ in range(3):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "", "after": "<ginno_subagent_result>不要改</ginno_subagent_result>"})
    r = await obs_mod.run_observer("dev")
    assert r["ok"] and r["created"] == 0 and not calls


async def test_observer_llm_judgment_creates_pending(isolated_l2, monkeypatch):
    _enable_observer(monkeypatch)
    _fake_model(monkeypatch, {
        "is_rule": True, "trigger": "生成 SQL 前", "behavior": "先 EXPLAIN 给用户看",
        "domain": "code-style", "scope": "project",
    })
    for _ in range(20):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "直接跑了 delete", "after": "不对，先给我看影响行数",
                 "project": "demo"})
    r = await obs_mod.run_observer("dev")
    assert r["ok"] and r["created"] == 1
    from ginno_runtime.instincts import list_instincts
    inst = [i for i in list_instincts("dev") if i.source == "user-correction"][0]
    assert inst.status == "pending"
    assert inst.behavior.startswith("先 EXPLAIN")
    # 位点前进：再跑 → few-observations
    r2 = await obs_mod.run_observer("dev")
    assert r2["skipped"] == "few-observations"


async def test_observer_matching_reinforces_not_duplicating(isolated_l2, monkeypatch):
    _enable_observer(monkeypatch)
    from ginno_runtime.instincts.store import save_instinct
    from ginno_runtime.instincts.types import Instinct
    save_instinct(Instinct(id="e1", agent_id="dev", trigger="生成 SQL 前", behavior="先 EXPLAIN",
                           confidence=0.5, status="pending", scope="project",
                           project_slug="demo"))
    _fake_model(monkeypatch, {
        "is_rule": True, "trigger": "生成 SQL 前", "behavior": "另一个行为",
        "domain": "code-style", "scope": "project",
    })
    for _ in range(20):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "b", "after": "a", "project": "demo"})
    r = await obs_mod.run_observer("dev")
    assert r["ok"] and r["reinforced"] >= 1 and r["created"] == 0
    from ginno_runtime.instincts import list_instincts
    assert len([i for i in list_instincts("dev") if i.source == "user-correction"]) == 0


def test_observer_state_and_analyze_endpoints(isolated_l2, monkeypatch):
    """P0 可见化：observer-state 状态行 + analyze 立即分析（force）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ginno_runtime.api import instincts as api_mod

    app = FastAPI()
    app.include_router(api_mod.router)
    app.include_router(api_mod.agent_router)
    client = TestClient(app)

    # 旧无作用域入口不再返回全库：缺身份 → 400 + 结构化错误码
    legacy = client.get("/api/instincts/observer-state")
    assert legacy.status_code == 400 and legacy.json()["detail"]["code"] == "INSTINCT_AGENT_REQUIRED"
    st = client.get("/api/agents/dev/instincts/observer-state").json()
    # 路由顺序守卫：observer-state 不能被 /{instinct_id} 吞掉
    assert "resolved_provider" in st
    assert st["total"] == 0 and st["fresh"] == 0 and st["enabled"] is True

    r = client.post("/api/agents/dev/instincts/analyze").json()
    assert r["skipped"] == "no-observations"

    _enable_observer(monkeypatch)
    _fake_model(monkeypatch, {
        "is_rule": True, "trigger": "api 触发", "behavior": "api 行为",
        "domain": "workflow", "scope": "project",
    })
    for _ in range(3):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "b", "after": "a", "project": "demo"})
    r2 = client.post("/api/agents/dev/instincts/analyze").json()
    assert r2["ok"] and r2["created"] == 1
    st2 = client.get("/api/agents/dev/instincts/observer-state").json()
    assert st2["offset"] == 3 and st2["fresh"] == 0


async def test_observer_failure_only_retries_unprocessed_observations(isolated_l2, monkeypatch):
    _enable_observer(monkeypatch)
    rule = json.dumps({"is_rule": True, "trigger": "Reporting results", "behavior": "Use short sentences"})
    replies = iter([rule, "invalid model reply", rule, '{"is_rule":false}'])

    class Model:
        async def ainvoke(self, messages):
            from langchain_core.messages import AIMessage

            return AIMessage(content=[{"type": "text", "text": next(replies)}])

    monkeypatch.setattr(obs_mod, "build_model", lambda *_: Model())
    for _ in range(3):
        observe({"agent_id": "dev", "type": "user_correction", "before": "before", "after": "after"})

    failed = await obs_mod.run_observer("dev", force=True)
    assert failed["ok"] is False
    assert failed["processed"] == 1 and failed["created"] == 1
    state = obs_mod._load_state("dev")
    assert state["offset"] == 1 and state["last_error"] == failed["error"]
    assert "valid rule" in failed["error"]

    success = await obs_mod.run_observer("dev", force=True)
    assert success == {"ok": True, "processed": 2, "created": 0, "reinforced": 1, "error": ""}
    state = obs_mod._load_state("dev")
    assert state["offset"] == 3 and state["last_error"] == ""


async def test_observer_vague_correction_not_rule(isolated_l2, monkeypatch):
    _enable_observer(monkeypatch)
    judged: list[str] = []

    def _model(payload, _m=None):
        class R:
            content = json.dumps({"is_rule": False})

        class M:
            async def ainvoke(self, msgs):
                judged.append(str(msgs))
                return R()

        return M()

    monkeypatch.setattr(obs_mod, "build_model", _model)
    monkeypatch.setattr(obs_mod.usage_mod, "record_message", lambda *a, **k: None)
    for _ in range(20):
        observe({"agent_id": "dev", "type": "user_correction", "reason": "correction-word",
                 "before": "b", "after": "a"})
    r = await obs_mod.run_observer("dev")
    # 20 条全部送到判定模型并判为「非规则」：零新建不是因为没判、报错或跳过
    assert len(judged) == 20
    assert r == {"ok": True, "created": 0, "reinforced": 0, "processed": 20, "error": ""}


async def test_background_observer_uses_the_active_anthropic_event_loop(isolated_l2, monkeypatch):
    """Finish the observer while another stream still holds the shared HTTP pool."""
    import httpx2
    from anthropic import _base_client

    from ginno_runtime import server_shared as shared
    from ginno_runtime.models import _healing_chat_anthropic

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(shared, "_MAIN_LOOP", loop)
    monkeypatch.setattr(
        _base_client, "DEFAULT_CONNECTION_LIMITS", httpx2.Limits(keepalive_expiry=0.05),
    )
    foreground_started = threading.Event()
    finish_foreground = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            foreground = body["model"] == "foreground-fixture"
            message = {
                "id": "msg_fixture", "type": "message", "role": "assistant", "content": [],
                "model": body["model"], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            }
            events = [{"type": "message_start", "message": message}]
            if foreground:
                answer = "fixture complete"
                text_index = 0
            else:
                answer = '```json\n{"is_rule":true,"trigger":"Dispatch a task","behavior":"Check its scope"}\n```'
                text_index = 1
                events.extend([
                    {"type": "content_block_start", "index": 0, "content_block": {
                        "type": "thinking", "thinking": 'Considered {"is_rule":false}', "signature": "fixture",
                    }},
                    {"type": "content_block_stop", "index": 0},
                ])
            events.extend([
                {"type": "content_block_start", "index": text_index, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": text_index, "delta": {"type": "text_delta", "text": answer}},
                {"type": "content_block_stop", "index": text_index},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                 "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ])
            first, *remaining = [f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events]
            tail = b"".join(remaining)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(first) + len(tail)))
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            if foreground:
                foreground_started.set()
                if not finish_foreground.wait(timeout=6):
                    return
            self.wfile.write(tail)

    _enable_observer(monkeypatch)
    observe({"agent_id": "dev", "type": "user_correction", "before": "example", "after": "example correction"})
    observer_done = loop.create_future()
    run_observer = obs_mod.run_observer

    async def track_observer(*args, **kwargs):
        result = await run_observer(*args, **kwargs)
        loop.call_soon_threadsafe(observer_done.set_result, (asyncio.get_running_loop(), result))

    monkeypatch.setattr(obs_mod, "run_observer", track_observer)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.05), daemon=True,
        )
        server_thread.start()
        options = {
            "base_url": f"http://127.0.0.1:{server.server_port}", "api_key": "fixture-only",
            "timeout": 5.0, "streaming": True, "max_retries": 0,
        }
        foreground = _healing_chat_anthropic()(model="foreground-fixture", **options)
        observer = _healing_chat_anthropic()(
            model="observer-fixture", thinking={"type": "enabled", "budget_tokens": 1024}, **options,
        )
        monkeypatch.setattr(obs_mod, "build_model", lambda *_: observer)
        stream = asyncio.create_task(foreground.ainvoke("fixture"))
        try:
            assert await asyncio.to_thread(foreground_started.wait, 4)
            await asyncio.to_thread(obs_mod.maybe_run_observer, "dev", "observer-fixture", True)
            observer_loop, result = await asyncio.wait_for(observer_done, timeout=5)
            assert result["error"] == ""
            assert result["ok"] and result["created"] == 1
            assert obs_mod._load_state("dev")["offset"] == 1
            # The foreground stream now reaps the idle observer connection.
            await asyncio.sleep(0.1)
            finish_foreground.set()
            assert (await asyncio.wait_for(stream, timeout=5)).content == "fixture complete"
            assert observer_loop is loop
            assert foreground._async_client._client is observer._async_client._client
        finally:
            finish_foreground.set()
            if not stream.done():
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
            await foreground._async_client.close()
            await asyncio.to_thread(server.shutdown)
            server_thread.join(timeout=2)


async def test_auto_observer_offloads_turn_preparation(monkeypatch):
    owner = threading.get_ident()
    captured = []
    done = asyncio.Event()

    def prepare():
        captured.append(threading.get_ident())

    async def analyze(agent_id, session_id, force):
        captured.extend((threading.get_ident(), agent_id, session_id, force))
        done.set()

    monkeypatch.setattr(obs_mod, "run_observer", analyze)
    obs_mod.maybe_run_observer("dev", "session-fixture", prepare=prepare)
    await asyncio.wait_for(done.wait(), timeout=3)
    assert captured[0] != owner
    assert captured[1:] == [owner, "dev", "session-fixture", False]
