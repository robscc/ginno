"""遗言模式（docs/lastwords-design.md）单测。

覆盖：快照组装（§2 字段/注入消息排除）、write/consume round-trip、
TTL 过期、exactly-once（consume 后文件删）、session 不存在静默丢弃、
空标记、WAL 节流、prepare API（TestClient + 伪造活跃 turn）、恢复流程
（notify aupdate_state 注入 / auto headless turn / off / 安全分级——
auto 只对 reason=dev-swap 生效）、band/continuation 渲染格式。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime import lastwords, server_shared
from ginno_runtime.api import devswap

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

MSGS = [
    HumanMessage(content="早前的问题"),
    AIMessage(content="早前的回答"),
    HumanMessage(content="帮我跑一遍 dev-swap 验证遗言模式"),
    AIMessage(
        content="正在构建 runtime bundle……",
        tool_calls=[{"name": "bash", "args": {"command": "make app"}, "id": "tc1"}],
    ),
]


def _fake_loader(slug: str, sid: str) -> list:
    messages = list(MSGS)
    if turn_id := server_shared._RUNNING_TURNS.get(sid):
        messages[2] = messages[2].model_copy(update={"id": turn_id})
    return messages


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    server_shared._RUNNING_TURNS.clear()
    lastwords._LAST_WRITE_AT.clear()
    lastwords._EFFORT.clear()
    lastwords._PENDING_RESUME.clear()
    lastwords._SHUTTING_DOWN = False
    yield
    server_shared._RUNNING_TURNS.clear()
    lastwords._LAST_WRITE_AT.clear()
    lastwords._EFFORT.clear()
    lastwords._PENDING_RESUME.clear()
    lastwords._SHUTTING_DOWN = False


@pytest.fixture
def api_client():
    app = FastAPI()
    app.include_router(devswap.router)
    return TestClient(app, client=("127.0.0.1", 51000))


def _write_valid(sid: str, reason: str = "dev-swap", **over) -> dict:
    snap = lastwords.snapshot_from_messages(
        sid, "default", MSGS, reason=reason, fingerprint_old="abc123def456"
    )
    snap.update(over)
    lastwords._write_atomic(lastwords._path(sid), snap)
    return snap


# --------------------------------------------------------------------------- #
# 设置读取
# --------------------------------------------------------------------------- #


class TestMode:
    def test_default_notify(self, isolated_home: Path):
        assert lastwords.mode() == "notify"

    def test_reads_settings(self, isolated_home: Path):
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        assert lastwords.mode() == "auto"

    def test_invalid_falls_back(self, isolated_home: Path):
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "yolo"}}})
        )
        assert lastwords.mode() == "notify"

    def test_missing_settings_file(self, isolated_home: Path):
        assert lastwords.mode() == "notify"


# --------------------------------------------------------------------------- #
# 快照组装（§2）
# --------------------------------------------------------------------------- #


class TestSnapshot:
    def test_fields(self):
        snap = lastwords.snapshot_from_messages(
            "s1", "default", MSGS, reason="dev-swap", fingerprint_old="fp1"
        )
        assert snap["session_id"] == "s1"
        assert snap["project"] == "default"
        assert snap["reason"] == "dev-swap"
        assert snap["fingerprint_old"] == "fp1"
        assert snap["user_request_head"] == "帮我跑一遍 dev-swap 验证遗言模式"
        assert "构建" in snap["last_agent_message"]
        assert snap["running_tools"] == ["bash"]
        assert snap["ts"] > 0

    def test_injected_messages_skipped_for_user_head(self):
        msgs = [
            HumanMessage(content="真实请求"),
            AIMessage(content="工作中"),
            HumanMessage(
                content="[task finished] noise",
                additional_kwargs={"ginno_task_event": {"task": "t_1"}},
            ),
            HumanMessage(
                content="[lastwords] noise",
                additional_kwargs={"ginno_lastwords": {"session_id": "s"}},
            ),
        ]
        snap = lastwords.snapshot_from_messages("s", "default", msgs, reason="signal")
        assert snap["user_request_head"] == "真实请求"

    def test_head_truncated_to_500(self):
        msgs = [HumanMessage(content="x" * 800)]
        snap = lastwords.snapshot_from_messages("s", "default", msgs, reason="signal")
        assert len(snap["user_request_head"]) == 500

    def test_multimodal_content(self):
        msgs = [
            HumanMessage(
                content=[
                    {"type": "text", "text": "看这张图"},
                    {"type": "image_url", "image_url": {"url": "data:..."}},
                ]
            )
        ]
        snap = lastwords.snapshot_from_messages("s", "default", msgs, reason="signal")
        assert snap["user_request_head"] == "看这张图"


# --------------------------------------------------------------------------- #
# write / consume round-trip + TTL + exactly-once
# --------------------------------------------------------------------------- #


class TestWriteConsume:
    def test_round_trip(self, monkeypatch: pytest.MonkeyPatch, isolated_home: Path):
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        server_shared._RUNNING_TURNS["s1"] = "turn-1"
        n = lastwords.write_lastwords("dev-swap", fingerprint_old="fp9")
        assert n == 1
        entries = lastwords.consume_lastwords()
        assert len(entries) == 1
        snap = entries[0]
        assert snap["session_id"] == "s1"
        assert snap["reason"] == "dev-swap"
        assert snap["turn_id"] == "turn-1"
        assert snap["user_request_head"] == "帮我跑一遍 dev-swap 验证遗言模式"
        # consume 不删——恢复流程处置后 drop
        assert lastwords._path("s1").exists()
        lastwords.drop_lastwords("s1")
        assert not lastwords._path("s1").exists()
        assert lastwords.consume_lastwords() == []

    def test_no_active_turn_writes_marker(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        n = lastwords.write_lastwords("dev-swap")
        assert n == 0
        marker = lastwords.lastwords_dir() / "_marker.json"
        assert marker.exists()
        doc = json.loads(marker.read_text())
        assert doc["reason"] == "dev-swap"
        # marker 消费即删，不产出注入条目
        assert lastwords.consume_lastwords() == []
        assert not marker.exists()

    def test_running_reason_no_marker_when_idle(self, monkeypatch: pytest.MonkeyPatch):
        # WAL 写（reason=running）在空闲时不落 marker——它不是显式预告
        n = lastwords.write_lastwords("running")
        assert n == 0
        assert not (lastwords.lastwords_dir() / "_marker.json").exists()

    def test_ttl_expired_dropped(self, isolated_home: Path):
        _write_valid("s-old", ts=int(time.time()) - lastwords.TTL_S - 5)
        assert lastwords.consume_lastwords() == []
        assert not lastwords._path("s-old").exists()

    def test_within_ttl_kept(self):
        _write_valid("s-new", ts=int(time.time()) - 60)
        assert _kept() == [("s-new", "dev-swap")]

    def test_corrupt_file_dropped(self):
        lastwords.lastwords_dir().mkdir(parents=True, exist_ok=True)
        (lastwords.lastwords_dir() / "s-bad.json").write_text("{not json")
        assert lastwords.consume_lastwords() == []
        assert not (lastwords.lastwords_dir() / "s-bad.json").exists()

    def test_missing_session_id_dropped(self):
        _write_valid("s-anon", session_id="")
        assert lastwords.consume_lastwords() == []

    def test_multi_sessions(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        server_shared._RUNNING_TURNS.update({"s1": "t1", "s2": "t2"})
        assert lastwords.write_lastwords("signal") == 2
        entries = lastwords.consume_lastwords()
        assert {e["session_id"] for e in entries} == {"s1", "s2"}


# --------------------------------------------------------------------------- #
# WAL 节流
# --------------------------------------------------------------------------- #


class TestWalThrottle:
    def test_tool_boundary_throttled(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords._LAST_WRITE_AT["s1"] = time.monotonic()  # 刚写过
        lastwords.note_tool_boundary("s1", "t1", "default", MSGS)
        assert not lastwords._path("s1").exists()
        # 间隔已过 → 写
        lastwords._LAST_WRITE_AT["s1"] = time.monotonic() - 10
        lastwords.note_tool_boundary("s1", "t1", "default", MSGS)
        assert lastwords._path("s1").exists()
        snap = json.loads(lastwords._path("s1").read_text())
        assert snap["reason"] == "running"

    def test_turn_start_writes_immediately(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s2", "t9", "default")
        snap = json.loads(lastwords._path("s2").read_text())
        assert snap["reason"] == "running" and snap["turn_id"] == "t9"
        assert snap["session_id"] == "s2" and snap["project"] == "default"

    def test_turn_end_removes_file(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s3", "t3", "default")
        assert lastwords._path("s3").exists()
        lastwords.note_turn_end("s3", "t3")
        assert not lastwords._path("s3").exists()
        assert "s3" not in lastwords._LAST_WRITE_AT


# --------------------------------------------------------------------------- #
# prepare API
# --------------------------------------------------------------------------- #


class TestPrepareApi:
    def test_prepare_writes_snapshot(self, api_client: TestClient, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        server_shared._RUNNING_TURNS["sess-live"] = "turn-x"
        r = api_client.post("/api/devswap/lastwords/prepare", json={"fingerprint_old": "fp-old"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["count"] == 1 and body["mode"] == "notify"
        snap = json.loads(lastwords._path("sess-live").read_text())
        assert snap["reason"] == "dev-swap"
        assert snap["fingerprint_old"] == "fp-old"

    def test_prepare_idle_writes_marker(self, api_client: TestClient):
        r = api_client.post("/api/devswap/lastwords/prepare", json={})
        assert r.json() == {"ok": True, "count": 0, "mode": "notify"}
        assert (lastwords.lastwords_dir() / "_marker.json").exists()

    def test_prepare_local_only(self):
        app = FastAPI()
        app.include_router(devswap.router)
        with TestClient(app) as c:  # 默认 client host=“testclient”=非本机
            r = c.post("/api/devswap/lastwords/prepare", json={})
        assert r.json().get("error") == "local-only"


# --------------------------------------------------------------------------- #
# 恢复流程
# --------------------------------------------------------------------------- #


class FakeGraph:
    def __init__(self):
        self.updates: list[tuple[dict, dict]] = []

    async def aupdate_state(self, config, update, as_node=None):
        self.updates.append((config, update))


def _fake_session(sid: str, graph: FakeGraph) -> dict:
    return {
        "session_id": sid,
        "project_slug": "default",
        "graph": graph,
        "agent_id": "agent-1",
    }


class TestRecover:
    async def test_notify_injects_and_drops(self, monkeypatch: pytest.MonkeyPatch):
        _write_valid("s-rec", reason="dev-swap")
        g = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, g),
        )
        pushed: list[tuple[str, dict]] = []

        async def fake_push(event, data):
            pushed.append((event, data))

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        n = await lastwords.recover_lastwords()
        # 挂起待确认不计 restored（2026-11-16）；带已注入、pending 已挂
        assert n == 0
        # aupdate_state 追加了一条 HumanMessage（带 ginno_task_event 戳）
        assert len(g.updates) == 1
        cfg, upd = g.updates[0]
        assert cfg["configurable"]["thread_id"] == "s-rec"
        msg = upd["messages"][0]
        assert msg.content.startswith("[lastwords]")
        kw = msg.additional_kwargs["ginno_task_event"]
        assert kw["kind"] == "lastwords" and kw["task"].startswith("lastwords-")
        # 2026-11-16 语义变更：人工会话改为**挂起待确认**——文件保留到
        # 用户点「恢复」/「忽略」才处置（exactly-once 由 resume/dismiss 收口）。
        assert lastwords._path("s-rec").exists()
        assert lastwords.pending_resume_snapshot("s-rec") is not None
        # 广播的是待确认事件（可操作），不再是被动的 restored 回执
        assert pushed and pushed[0][0] == "runtime.lastwords_pending"
        assert pushed[0][1]["session_id"] == "s-rec"

    async def test_session_gone_silent_drop(self, monkeypatch: pytest.MonkeyPatch):
        _write_valid("s-gone")
        monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", lambda sid: None)
        n = await lastwords.recover_lastwords()
        assert n == 0
        assert not lastwords._path("s-gone").exists()

    async def test_off_mode_drops_without_inject(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "off"}}})
        )
        _write_valid("s-off")
        g = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, g),
        )
        assert await lastwords.recover_lastwords() == 0
        assert not g.updates
        assert not lastwords._path("s-off").exists()

    async def test_auto_direct_run_on_reboot(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """2026-11-19 恢复语义：人工会话 mode=auto → 重启恢复**直接续跑**
        （不挂起、不出待确认卡），headless turn 带 origin=lastwords；
        遗言文件消费即删（exactly-once 由文件删除保证）。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        _write_valid("s-auto", reason="dev-swap")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )
        calls: list[dict] = []

        async def fake_run_stream(ws, graph, config, text, session, agent_id, **kw):
            calls.append({"config": config, "text": text, "kw": kw})
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)

        n = await lastwords.recover_lastwords()
        assert n == 1  # 1 条已恢复（auto 直跑）
        assert len(calls) == 1
        cfg = calls[0]["config"]["configurable"]
        assert cfg["thread_id"] == "s-auto"
        assert cfg["usage_source"] == "lastwords"
        assert calls[0]["text"].startswith("[lastwords]")
        assert calls[0]["kw"]["origin"] == "lastwords"
        # 不挂起：没有待确认注册表条目、没有 pending 广播
        assert "s-auto" not in lastwords._PENDING_RESUME
        # 文件已消费删除
        assert not lastwords._path("s-auto").exists()

    async def test_notify_pending_confirm_then_resume(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """默认 notify：人工会话挂起待确认（注入带 + 广播 lastwords_pending，
        不直跑）；resume_pending 才 headless 续跑（异步化 + exactly-once）。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "notify"}}})
        )
        _write_valid("s-auto", reason="dev-swap", turn_id="segment", registered_turn_id="ui-turn")
        graph = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, graph),
        )
        calls: list[dict] = []

        async def fake_run_stream(ws, graph, config, text, session, agent_id, **kw):
            calls.append({"config": config, "text": text, "kw": kw})
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        events: list[tuple] = []

        async def fake_push(event, payload):
            events.append((event, payload))

        import ginno_runtime.server_shared as shared

        monkeypatch.setattr(shared, "_push_global_event", fake_push)
        # 捕获 spawn_bg 任务：resume_pending 异步化后立即返回，需 await 后台
        # 任务才能验终态（2026-11-17 修 Load failed）。
        spawned: list = []
        _real_spawn = shared.spawn_bg

        def _capture(coro):
            t = _real_spawn(coro)
            spawned.append(t)
            return t

        monkeypatch.setattr(shared, "spawn_bg", _capture)

        # 第一段：recover → pending（不直跑）
        n = await lastwords.recover_lastwords()
        assert n == 0
        assert calls == []
        assert "s-auto" in lastwords._PENDING_RESUME
        assert events and events[0][0] == "runtime.lastwords_pending"
        assert events[0][1]["session_id"] == "s-auto"
        # 遗言文件保留（resume/dismiss 才处置）
        assert lastwords._path("s-auto").exists()

        # 第二段：确认续跑 → 立即返回（非阻塞）+ 后台 headless turn
        r = await lastwords.resume_pending("s-auto")
        assert r["ok"] is True
        # 异步化关键：resume 不等 turn 跑完就返回（修「恢复失败：Load failed」）
        assert calls == []
        for t in spawned:
            await t
        assert len(calls) == 1
        cfg = calls[0]["config"]["configurable"]
        assert cfg["thread_id"] == "s-auto"
        assert cfg["usage_source"] == "lastwords"
        assert calls[0]["text"].startswith("[lastwords]")
        assert calls[0]["kw"]["origin"] == "lastwords"
        assert not lastwords._path("s-auto").exists()
        assert "s-auto" not in lastwords._PENDING_RESUME

        notice = graph.updates[0][1]["messages"][0].additional_kwargs["ginno_lastwords"]["recovery"]
        assert notice["sourceTurnId"] == "ui-turn" and "resumeTurnId" not in notice
        live = cfg["_lastwords_recovery"]
        assert live == {**notice, "resumeTurnId": cfg["turn_id"]}
        assert live == calls[0]["kw"]["user_extra_kwargs"]["ginno_lastwords"]["recovery"]

        # 第三段：重复确认 → no_pending（exactly-once）
        assert (await lastwords.resume_pending("s-auto"))["ok"] is False

    async def test_resume_returns_before_turn_completes(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """回归（2026-11-17「恢复失败：Load failed」）：resume_pending 必须在
        续跑 turn 完成前返回——慢 turn 绝不阻塞 HTTP 响应（否则浏览器 fetch
        空闲超时抛 Load failed）。用默认 notify 造挂起点（auto 在
        2026-11-19 语义下 recover 即直跑，等不到 resume 环节）。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "notify"}}})
        )
        _write_valid("s-slow", reason="dev-swap")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )
        import ginno_runtime.server_shared as shared

        async def _noop(*a, **k):
            pass

        monkeypatch.setattr(shared, "_push_global_event", _noop)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_turn(session, snap):
            started.set()
            await finish.wait()
            return "completed"

        monkeypatch.setattr(lastwords, "_run_lastwords_turn", slow_turn)
        await lastwords.recover_lastwords()  # 人工会话 → 挂起待确认
        assert "s-slow" in lastwords._PENDING_RESUME
        # slow_turn 阻塞在 finish 上；resume 若同步 await 它会永远不返回 →
        # wait_for 2s 超时即证明阻塞回归。异步化则立即返回 ok。
        r = await asyncio.wait_for(lastwords.resume_pending("s-slow"), timeout=2)
        assert r["ok"] is True
        await asyncio.sleep(0)  # 让后台任务起步
        assert started.is_set()
        assert not finish.is_set()  # turn 未完成，resume 已返回（非阻塞实锤）
        finish.set()
        await asyncio.sleep(0.03)
        assert "s-slow" not in lastwords._PENDING_RESUME

    async def test_auto_signal_stays_notify(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """2026-11-19 新语义：mode=auto 对 signal（优雅重启）的人工会话也
        **直接续跑**——用户显式 opt-in 接受重启后自动接着干；restored=1、
        遗言文件消费删除。挂起待确认的守卫由默认 notify 承担（见
        test_notify_pending_confirm_then_resume）。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        _write_valid("s-sig", reason="signal")
        g = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, g),
        )
        stream_calls: list = []

        async def fake_run_stream(*a, **kw):
            stream_calls.append(1)
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        assert await lastwords.recover_lastwords() == 1  # 直接续跑完成
        assert stream_calls and not g.updates  # 跑了 turn，**没注入折叠带**
        assert lastwords.pending_resume_snapshot("s-sig") is None
        assert not lastwords._path("s-sig").exists()

    async def test_auto_signal_subagent_runs_headless_turn(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """首跑追加：subagent 会话（headless）+ app 重启（signal）→ 自动续跑。

        人工会话续 notify、subagent 放宽到 signal/running——子会话无人点
        「继续」，自动续跑零打扰；归因 origin=lastwords。
        """
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        ts = time.time()
        _write_valid(
            "s-sub",
            reason="signal",
            ts=int(ts),
            effort=_effort(5, 200.0, ts=ts),  # 门槛正交：高价值才走到续跑
        )

        def fake_ensure(sid: str) -> dict:
            s = _fake_session(sid, FakeGraph())
            s["type"] = "subagent"
            s["parent_session_id"] = "s-parent"
            s["depth"] = 0
            return s

        monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", fake_ensure)
        calls: list[dict] = []

        async def fake_run_stream(ws, graph, config, text, session, agent_id, **kw):
            calls.append({"config": config, "kw": kw})
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        assert await lastwords.recover_lastwords() == 1
        assert len(calls) == 1
        assert calls[0]["config"]["configurable"]["usage_source"] == "lastwords"
        assert calls[0]["kw"]["origin"] == "lastwords"

    async def test_auto_running_subagent_runs_headless_turn(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """WAL 残留 running（kill_stale SIGKILL 场景）的 subagent 遗言同样续跑。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        _write_valid("s-sub2", reason="running")

        def fake_ensure(sid: str) -> dict:
            s = _fake_session(sid, FakeGraph())
            s["type"] = "subagent"
            return s

        monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", fake_ensure)
        calls: list = []

        async def fake_run_stream(*a, **kw):
            calls.append(kw)
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        assert await lastwords.recover_lastwords() == 1
        assert len(calls) == 1

    async def test_notify_mode_subagent_stays_notify(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """mode=notify（默认）下 subagent 也不自动续跑——放宽只作用于 auto。"""
        _write_valid("s-sub3", reason="signal")

        def fake_ensure(sid: str) -> dict:
            s = _fake_session(sid, g)
            s["type"] = "subagent"
            return s

        g = FakeGraph()
        monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", fake_ensure)
        stream_calls: list = []

        async def fake_run_stream(*a, **kw):
            stream_calls.append(1)
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        assert await lastwords.recover_lastwords() == 1
        assert g.updates and not stream_calls

    def test_low_effort_subagent_dropped_before_auto(self, isolated_home: Path):
        """门槛正交：低价值 subagent 遗言（0 工具/短时长）续跑前就被 consume 丢弃。"""
        ts = time.time()
        _write_valid(
            "s-sub-low",
            reason="signal",
            ts=int(ts),
            effort=_effort(0, 8.0, ts=ts),
        )
        assert lastwords.consume_lastwords() == []
        assert not lastwords._path("s-sub-low").exists()

    def test_is_subagent_session_dict_and_meta(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """判据：session dict 的 type 字段优先，缺失回落磁盘 meta。"""
        assert lastwords.is_subagent_session({"type": "subagent"}) is True
        assert lastwords.is_subagent_session({"type": "chat"}) is False
        assert lastwords.is_subagent_session(None) is False
        # dict 无 type → 回落 session_meta._find_meta（磁盘 index 的真源）
        import ginno_runtime.session_meta as sm

        monkeypatch.setattr(sm, "_find_meta", lambda sid: None)
        assert lastwords.is_subagent_session({"session_id": "s-x"}) is False
        monkeypatch.setattr(sm, "_find_meta", lambda sid: ({"type": "subagent"}, "default"))
        assert lastwords.is_subagent_session({"session_id": "s-x"}) is True


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #


class TestRender:
    def test_band_format(self):
        snap = {
            "reason": "dev-swap",
            "user_request_head": "帮我跑一遍 dev-swap 验证遗言模式",
            "fingerprint_old": "abcdef1234567890",
            "bg_tasks": ["t_1", "t_2"],
        }
        band = lastwords.render_band(snap)
        assert band.startswith("[lastwords] dev-swap 重启恢复：")
        assert "帮我跑一遍" in band
        assert "旧指纹 abcdef123456" in band
        assert "后台任务 2 个" in band

    def test_band_truncates_long_head(self):
        band = lastwords.render_band({"reason": "signal", "user_request_head": "长" * 200})
        assert "…" in band
        assert len(band) < 160

    def test_continuation_mentions_all_sections(self):
        text = lastwords.render_continuation(
            {
                "user_request_head": "修复构建",
                "last_agent_message": "跑到单测阶段",
                "bg_tasks": ["t_9"],
            }
        )
        assert text.startswith("[lastwords]")
        assert "修复构建" in text
        assert "跑到单测阶段" in text
        assert "t_9" in text


# --------------------------------------------------------------------------- #
# 首跑质量修（2026-11-07）：恢复价值门槛 / running TTL 收紧 / bg 实时核对 /
# WAL effort 计数 / 优雅关闭保护
# --------------------------------------------------------------------------- #


def _kept(*, now: float | None = None) -> list[tuple[str, str]]:
    """consume 并返回 (session_id, reason) 列表：钉住「保留的是哪个会话、以何 reason」。"""
    entries = lastwords.consume_lastwords(now=now)
    return [(e["session_id"], e["reason"]) for e in entries]


def _effort(tool_calls: int, elapsed_s: float, *, ts: float | None = None) -> dict:
    """构造与快照 ts 相对偏移的 effort（started_at = ts - elapsed）。"""
    t = time.time() if ts is None else ts
    return {"turn_id": "t-e", "started_at": t - elapsed_s, "tool_calls": tool_calls}


class TestEffortGate:
    """门槛过滤矩阵（consume 时判定，低价值静默丢弃删文件）。"""

    def test_running_chitchat_dropped(self, isolated_home: Path):
        """首跑实况复现：闲聊 turn（0 工具、10s）→ 静默丢弃不注入。"""
        ts = time.time()
        _write_valid("s-chat", reason="running", ts=int(ts), effort=_effort(0, 10.0, ts=ts))
        assert lastwords.consume_lastwords() == []
        assert not lastwords._path("s-chat").exists()

    def test_running_min_tool_calls_kept(self):
        ts = time.time()
        _write_valid("s-tools", reason="running", ts=int(ts), effort=_effort(3, 5.0, ts=ts))
        entries = lastwords.consume_lastwords()
        assert len(entries) == 1 and entries[0]["session_id"] == "s-tools"

    def test_running_min_duration_kept(self):
        """0 工具但长 turn（纯生成 ≥120s）也值得恢复——时长维度放行。"""
        ts = time.time()
        _write_valid("s-long", reason="running", ts=int(ts), effort=_effort(0, 121.0, ts=ts))
        assert _kept() == [("s-long", "running")]

    def test_running_below_duration_dropped(self):
        ts = time.time()
        _write_valid("s-mid", reason="running", ts=int(ts), effort=_effort(1, 110.0, ts=ts))
        assert lastwords.consume_lastwords() == []

    def test_explicit_reason_halved_gate(self):
        """dev-swap/signal 门槛减半（3→2 工具 / 120→60s）：2 工具放行。"""
        ts = time.time()
        _write_valid("s-halved", reason="dev-swap", ts=int(ts), effort=_effort(2, 5.0, ts=ts))
        assert _kept() == [("s-halved", "dev-swap")]

    def test_explicit_reason_halved_duration(self):
        ts = time.time()
        _write_valid("s-hd", reason="signal", ts=int(ts), effort=_effort(0, 61.0, ts=ts))
        assert _kept() == [("s-hd", "signal")]

    def test_explicit_reason_still_drops_low(self):
        """减半后仍低于门槛（1 工具、30s）→ 丢弃。"""
        ts = time.time()
        _write_valid("s-low", reason="dev-swap", ts=int(ts), effort=_effort(1, 30.0, ts=ts))
        assert lastwords.consume_lastwords() == []

    def test_legacy_snapshot_without_effort_passes(self):
        """旧版本快照无 effort 信号 → 保守放行（不可判定的不误杀）。"""
        _write_valid("s-legacy", reason="running")
        assert "effort" not in json.loads(lastwords._path("s-legacy").read_text())
        assert len(lastwords.consume_lastwords()) == 1

    def test_settings_override(self, isolated_home: Path):
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"min_effort": {"tool_calls": 5}}}})
        )
        ts = time.time()
        _write_valid("s-3", reason="running", ts=int(ts), effort=_effort(3, 5.0, ts=ts))
        _write_valid("s-5", reason="running", ts=int(ts), effort=_effort(5, 5.0, ts=ts))
        got = {e["session_id"] for e in lastwords.consume_lastwords()}
        assert got == {"s-5"} and not lastwords._path("s-3").exists()

    @pytest.mark.parametrize(("reason", "threshold"), [("running", 120), ("signal", 60), ("dev-swap", 60)])
    def test_settings_zero_disables_tool_gate(self, isolated_home: Path, reason: str, threshold: int):
        """关闭工具维度后，即使有大量工具调用也只按时长判断。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"min_effort": {"tool_calls": 0}}}})
        )
        assert lastwords.min_effort() == (0, 120.0)
        ts = int(time.time())
        for sid, calls, duration in [("s-zero", 0, 5), ("s-many", 9, threshold - 1), ("s-ok", 0, threshold)]:
            _write_valid(sid, reason=reason, ts=ts, effort=_effort(calls, duration, ts=ts))
        assert {e["session_id"] for e in lastwords.consume_lastwords()} == {"s-ok"}
        assert not lastwords._path("s-zero").exists()
        assert not lastwords._path("s-many").exists()
        assert lastwords._path("s-ok").exists()

    def test_min_effort_reads_settings(self, isolated_home: Path):
        assert lastwords.min_effort() == (3, 120.0)
        (isolated_home / "settings.json").write_text(
            json.dumps(
                {"devswap": {"lastwords": {"min_effort": {"tool_calls": 7, "turn_seconds": 60}}}}
            )
        )
        assert lastwords.min_effort() == (7, 60.0)


class TestRunningTtl:
    """reason=running TTL 收紧到 15min（SIGKILL 残留过期更快）。"""

    def test_running_expired_at_16min(self):
        _write_valid(
            "s-r16",
            reason="running",
            ts=int(time.time()) - int(lastwords.RUNNING_TTL_S) - 60,
        )
        assert lastwords.consume_lastwords() == []
        assert not lastwords._path("s-r16").exists()

    def test_running_kept_at_14min(self):
        _write_valid(
            "s-r14",
            reason="running",
            ts=int(time.time()) - int(lastwords.RUNNING_TTL_S) + 60,
        )
        assert _kept() == [("s-r14", "running")]

    def test_signal_kept_past_running_ttl(self):
        """显式优雅关闭的遗言保持 1h TTL。"""
        _write_valid(
            "s-sig50",
            reason="signal",
            ts=int(time.time()) - int(lastwords.RUNNING_TTL_S) - 600,
        )
        # 过了 running 的 15min TTL 但仍在 1h 内：只有显式 reason 才保留
        assert _kept() == [("s-sig50", "signal")]

    def test_ttl_uses_consume_now(self):
        """TTL 以 consume 的 now 参数为准（不依赖文件 mtime）。"""
        now = time.time()
        _write_valid(
            "s-fut",
            reason="running",
            ts=int(now - lastwords.RUNNING_TTL_S - 1),
        )
        assert lastwords.consume_lastwords(now=now + 10) == []


class TestWalEffort:
    """WAL 写点维护工作量信号：计数不受节流丢写影响；write 合入 effort。"""

    def test_turn_start_snapshots_effort(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s-w1", "t1", "default")
        snap = json.loads(lastwords._path("s-w1").read_text())
        assert snap["effort"]["tool_calls"] == 0
        assert snap["effort"]["turn_id"] == "t1"
        assert snap["effort"]["started_at"] > 0

    def test_counter_survives_throttle(self, monkeypatch: pytest.MonkeyPatch):
        """节流命中的写盘不丢计数：3 次被节流后放开写盘，快照含 tool_calls=3。"""
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s-w2", "t2", "default")
        lastwords._LAST_WRITE_AT["s-w2"] = time.monotonic()  # 锁节流
        for _ in range(3):
            lastwords.note_tool_boundary("s-w2", "t2", "default", MSGS)
        assert lastwords._EFFORT["s-w2"]["tool_calls"] == 3
        lastwords._LAST_WRITE_AT["s-w2"] = time.monotonic() - 10  # 放开
        lastwords.note_tool_boundary("s-w2", "t2", "default", MSGS)
        snap = json.loads(lastwords._path("s-w2").read_text())
        assert snap["effort"]["tool_calls"] == 4

    def test_write_lastwords_merges_effort(self, monkeypatch: pytest.MonkeyPatch):
        """dev-swap/signal 显式落盘也带 effort（减半门槛判定需要数据）。"""
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s-w3", "t3", "default")
        for _ in range(4):
            lastwords.note_tool_boundary("s-w3", "t3", "default", MSGS)
        lastwords._LAST_WRITE_AT["s-w3"] = time.monotonic() - 10
        server_shared._RUNNING_TURNS["s-w3"] = "t3"
        assert lastwords.write_lastwords("signal") == 1
        snap = json.loads(lastwords._path("s-w3").read_text())
        assert snap["reason"] == "signal"
        assert snap["effort"]["tool_calls"] >= 4

    def test_turn_end_clears_effort(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s-w4", "t4", "default")
        lastwords.note_turn_end("s-w4", "t4")
        assert "s-w4" not in lastwords._EFFORT


class TestShutdownGuard:
    """优雅关闭保护：mark_shutdown 后 note_turn_end 不删遗言（SIGTERM 诊断 1a）。"""

    def test_note_turn_end_keeps_file_during_shutdown(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(lastwords, "_resolve_slug", lambda sid: "default")
        monkeypatch.setattr(lastwords, "_load_thread_messages", _fake_loader)
        lastwords.note_turn_start("s-sd", "t1", "default")
        assert lastwords._path("s-sd").exists()
        lastwords.mark_shutdown()
        lastwords.note_turn_end("s-sd", "t1")
        # 遗言保住：文件仍在、内容未被改写成 terminal，且仍可被启动扫描消费
        kept = json.loads(lastwords._path("s-sd").read_text())
        assert kept["session_id"] == "s-sd" and kept["turn_id"] == "t1"
        assert not kept.get("terminal")  # 未被改写成终态
        # 对照：非关闭态下同一调用会删文件（见 test_turn_end_removes_file）


class TestBgReconcile:
    """bg_tasks 注入前实时核对（数据源 = /api/tasks 同款 tasks/store index）。"""

    def test_done_tasks_removed_running_kept(self, monkeypatch: pytest.MonkeyPatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store,
            "read_index",
            lambda: {
                "t_a": {"status": task_store.STATUS_RUNNING},
                "t_b": {"status": "done"},
            },
        )
        snap = {"session_id": "s1", "bg_tasks": ["t_a", "t_b"]}
        lastwords.reconcile_bg_tasks(snap)
        assert snap["bg_tasks"] == ["t_a"]
        assert not snap.get("bg_tasks_unknown")
        assert "1 个" in lastwords.render_band(snap)

    def test_all_done_omits_note(self, monkeypatch: pytest.MonkeyPatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(task_store, "read_index", lambda: {"t_a": {"status": "done"}})
        snap = {"session_id": "s1", "bg_tasks": ["t_a"]}
        lastwords.reconcile_bg_tasks(snap)
        assert snap["bg_tasks"] == []
        assert "后台任务" not in lastwords.render_band(snap)

    def test_source_unreachable_marks_unknown(self, monkeypatch: pytest.MonkeyPatch):
        def boom():
            raise RuntimeError("task store down")

        monkeypatch.setattr("ginno_runtime.tasks.store.read_index", boom)
        snap = {"session_id": "s1", "bg_tasks": ["t_a", "t_b"]}
        lastwords.reconcile_bg_tasks(snap)
        assert snap["bg_tasks"] == ["t_a", "t_b"]  # 保留原列表
        assert snap.get("bg_tasks_unknown") is True
        band = lastwords.render_band(snap)
        assert "2 个" in band and "状态未知" in band

    def test_empty_bg_noop(self):
        snap = {"session_id": "s1", "bg_tasks": []}
        lastwords.reconcile_bg_tasks(snap)
        assert "bg_tasks_unknown" not in snap

    async def test_recover_reconciles_before_inject(self, monkeypatch: pytest.MonkeyPatch):
        """恢复流程集簇：注入文本只含仍在跑的 bg 任务。"""
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store,
            "read_index",
            lambda: {
                "t_live": {"status": task_store.STATUS_RUNNING},
                "t_dead": {"status": "done"},
            },
        )
        _write_valid("s-bg", reason="dev-swap", bg_tasks=["t_live", "t_dead"])
        g = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, g),
        )

        async def fake_push(event, data):
            pass

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        # 挂起待确认路径不计 restored（2026-11-16）；带仍已注入
        assert await lastwords.recover_lastwords() == 0
        band = g.updates[0][1]["messages"][0].content
        assert "1 个" in band and "2 个" not in band


# ── 2026-11-16：interrupted 后台任务采集 + 人工会话任意 reason 挂起待确认 ──────
#
# 事故：用户报「遗言好像没如我所愿触发过」。查明三因：
#   ① 默认 mode=notify 对人工会话只静默注入带 + 被动收件箱条目，无交互提示；
#   ② 待确认流程原条件 `auto AND dev-swap` 太窄，重启/崩溃拿不到；
#   ③ _running_bg_tasks 只收 running，把被重启杀掉的 interrupted 全过滤了
#      ——实测索引里 4 个 interrupted（含 SSH 隧道、CI watch）一个都没进带。


class TestInterruptedBgTasks:
    def test_interrupted_collected_separately_from_running(self, monkeypatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {
                "t_run": {"origin_session": "s1", "status": task_store.STATUS_RUNNING},
                "t_int": {"origin_session": "s1", "status": task_store.STATUS_INTERRUPTED},
                "t_fin": {"origin_session": "s1", "status": "finished"},
                "t_other": {"origin_session": "s2", "status": task_store.STATUS_INTERRUPTED},
            },
        )
        assert lastwords._running_bg_tasks("s1") == ["t_run"]
        assert lastwords._interrupted_bg_tasks("s1") == ["t_int"]

    def test_snapshot_carries_both_lists(self, monkeypatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {
                "t_run": {"origin_session": "s1", "status": task_store.STATUS_RUNNING},
                "t_int": {"origin_session": "s1", "status": task_store.STATUS_INTERRUPTED},
            },
        )
        snap = lastwords.snapshot_from_messages("s1", "default", [], reason="running")
        assert snap["bg_tasks"] == ["t_run"]
        assert snap["bg_interrupted"] == ["t_int"]

    def test_band_mentions_interrupted_as_rerunnable(self):
        band = lastwords.render_band({
            "user_request_head": "干活", "reason": "running",
            "bg_tasks": ["t1"], "bg_interrupted": ["t2", "t3"],
        })
        assert "1 个可收割" in band
        assert "2 个后台任务被中断" in band and "可重跑" in band

    def test_continuation_tells_agent_not_to_auto_rerun(self):
        """interrupted 已不在运行——必须让 agent 先问用户，不擅自重启。"""
        txt = lastwords.render_continuation({
            "user_request_head": "干活", "bg_interrupted": ["t2"],
        })
        assert "已不在运行" in txt
        assert "先问用户" in txt or "不要擅自重启" in txt

    def test_reconcile_keeps_only_still_interrupted(self, monkeypatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {
                "t_still": {"status": task_store.STATUS_INTERRUPTED},
                "t_restarted": {"status": task_store.STATUS_RUNNING},
            },
        )
        snap = {"session_id": "s1", "bg_tasks": [],
                "bg_interrupted": ["t_still", "t_restarted"]}
        lastwords.reconcile_bg_tasks(snap)
        assert snap["bg_interrupted"] == ["t_still"]

    def test_reconcile_runs_when_only_interrupted_present(self, monkeypatch):
        """bg_tasks 空但有 interrupted 时也必须核对（原实现会早退）。"""
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {"t_gone": {"status": "finished"}},
        )
        snap = {"session_id": "s1", "bg_tasks": [], "bg_interrupted": ["t_gone"]}
        lastwords.reconcile_bg_tasks(snap)
        assert snap["bg_interrupted"] == []

    def test_store_unavailable_does_not_raise(self, monkeypatch):
        from ginno_runtime.tasks import store as task_store

        def boom():
            raise OSError("disk gone")

        monkeypatch.setattr(task_store, "read_index", boom)
        assert lastwords._interrupted_bg_tasks("s1") == []


class TestPendingForAllReasons:
    @pytest.mark.parametrize("reason", ["running", "signal", "dev-swap"])
    @pytest.mark.parametrize("mode", ["notify"])
    async def test_human_session_any_reason_gets_pending(
        self, isolated_home, monkeypatch, reason, mode
    ):
        """默认 notify：人工会话任何 reason 都挂起待确认——但绝不自动跑
        turn。（mode=auto 在 2026-11-19 语义下任何 reason 都直接续跑，
        由 test_auto_direct_run_on_reboot / test_auto_signal_direct_run
        覆盖，不再参数化进本组。）"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": mode}}})
        )
        _write_valid("s-p", reason=reason)
        g = FakeGraph()
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, g),
        )
        stream_calls: list = []

        async def fake_run_stream(*a, **kw):
            stream_calls.append(1)
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        pushed: list = []

        async def fake_push(event, data):
            pushed.append((event, data))

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        n = await lastwords.recover_lastwords()
        assert stream_calls == [], f"{mode}/{reason} 不得自动跑 turn"
        assert n == 0, f"{mode}/{reason} 挂起不计 restored"
        snap = lastwords.pending_resume_snapshot("s-p")
        assert snap is not None
        # the pending card is built from the on-disk snapshot, not a stub:
        # exactly one notification, carrying the session and the reason
        assert snap["reason"] == reason and snap["session_id"] == "s-p"
        assert snap["fingerprint_old"] == "abc123def456"
        pend = [d for e, d in pushed if e == "runtime.lastwords_pending"]
        assert [(d["session_id"], d["reason"]) for d in pend] == [("s-p", reason)]
        # 文件保留至 resume/dismiss
        assert lastwords._path("s-p").exists()

    async def test_off_mode_still_drops_without_pending(self, isolated_home, monkeypatch):
        """off 语义不变：不注入不挂起，直接删。"""
        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "off"}}})
        )
        _write_valid("s-off", reason="running")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )
        await lastwords.recover_lastwords()
        assert lastwords.pending_resume_snapshot("s-off") is None
        assert not lastwords._path("s-off").exists()

    async def test_pending_payload_carries_head_and_interrupted(
        self, isolated_home, monkeypatch
    ):
        """广播必须带真实请求摘要与 interrupted 计数（原 head 恒空）。"""
        from ginno_runtime.tasks import store as task_store

        # reconcile 会实时核对——桩索引让这两个任务仍是 interrupted
        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {
                "t_a": {"status": task_store.STATUS_INTERRUPTED},
                "t_b": {"status": task_store.STATUS_INTERRUPTED},
            },
        )
        _write_valid("s-pay", reason="running", bg_interrupted=["t_a", "t_b"])
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )
        pushed: list = []

        async def fake_push(event, data):
            pushed.append((event, data))

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        await lastwords.recover_lastwords()
        payload = next(d for e, d in pushed if e == "runtime.lastwords_pending")
        assert payload["head"], "head 不得为空（原实现取不存在的 snap['head']）"
        assert payload["user_request_head"] == payload["head"]
        assert payload["bg_interrupted"] == 2
        assert payload["bg_interrupted_ids"] == ["t_a", "t_b"]
        assert payload["reason"] == "running"


# ── 2026-11-16：拉取式 pending 列表（修广播丢帧的最后一环）────────────────────
#
# 根因：_push_global_event 只遍历**当前活着的 socket**，无缓冲无重放；
# recover 在 lifespan +2s 广播，而前端 WS 重连间隔 3s → **真实帧经常先于
# socket 就绪发出，静默丢失**。这是用户「遗言好像没触发过」的最后一环。
# packaged e2e 作者实测撞上此竞态，不得不按契约补投一帧才测得下去。


class TestListPending:
    @pytest.fixture(autouse=True)
    def _clear_pending(self):
        """_PENDING_RESUME 是模块级 dict，跨测试泄漏会让 list_pending()[0]
        取到别的会话（实测 6 红全源于此）。前后都清，保证本类互不污染。"""
        lastwords._PENDING_RESUME.clear()
        yield
        lastwords._PENDING_RESUME.clear()

    def test_empty_when_nothing_pending(self):
        assert lastwords.list_pending() == []

    async def test_recover_then_list_exposes_entry(self, isolated_home, monkeypatch):
        """挂起后必须能被拉取到——这是前端重建决策卡的唯一可靠来源。"""
        _write_valid("s-list", reason="running")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )

        async def fake_push(event, data):
            pass

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        await lastwords.recover_lastwords()
        items = lastwords.list_pending()
        assert len(items) == 1
        it = items[0]
        assert it["session_id"] == "s-list"
        assert it["reason"] == "running"
        assert it["head"] and it["user_request_head"] == it["head"]
        assert "pending_at" in it

    async def test_list_carries_interrupted_counts(self, isolated_home, monkeypatch):
        from ginno_runtime.tasks import store as task_store

        monkeypatch.setattr(
            task_store, "read_index",
            lambda: {
                "t_i1": {"status": task_store.STATUS_INTERRUPTED},
                "t_i2": {"status": task_store.STATUS_INTERRUPTED},
            },
        )
        _write_valid("s-cnt", reason="signal", bg_interrupted=["t_i1", "t_i2"])
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )

        async def fake_push(event, data):
            pass

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        await lastwords.recover_lastwords()
        it = lastwords.list_pending()[0]
        assert it["bg_interrupted"] == 2
        assert it["bg_interrupted_ids"] == ["t_i1", "t_i2"]

    def test_expired_entry_purged_and_file_dropped(self, isolated_home):
        """过期条目拉取时顺手清掉（与 pending_resume_snapshot 同口径）。"""
        snap = _write_valid("s-old", reason="running")
        lastwords._PENDING_RESUME["s-old"] = {
            **snap,
            "pending_at": time.time() - lastwords.TTL_S - 10,
        }
        assert lastwords.list_pending() == []
        assert "s-old" not in lastwords._PENDING_RESUME
        assert not lastwords._path("s-old").exists()

    async def test_dismiss_removes_from_list(self, isolated_home, monkeypatch):
        _write_valid("s-dis", reason="running")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )

        async def fake_push(event, data):
            pass

        monkeypatch.setattr(server_shared, "_push_global_event", fake_push)
        await lastwords.recover_lastwords()
        assert len(lastwords.list_pending()) == 1
        lastwords.dismiss_pending("s-dis")
        assert lastwords.list_pending() == []

    def test_sorted_by_pending_at(self):
        now = time.time()
        for sid, age in (("s-new", 1), ("s-old2", 100)):
            lastwords._PENDING_RESUME[sid] = {
                "session_id": sid, "pending_at": now - age,
                "user_request_head": "x", "reason": "running",
            }
        got = [d["session_id"] for d in lastwords.list_pending()]
        assert got == ["s-old2", "s-new"]


class TestAutoRunInteractive:
    """2026-11-21 用户决策：遗言 auto 续跑不再标记无人值守——热切换/重启
    恢复的 turn 大多发生在用户眼前的会话页，ask_user 正常弹卡片等人，
    不走「自选默认 + 假设声明」分支（那留给真正无人守的通道）。"""

    async def test_auto_run_keeps_interactive(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from ginno_runtime.tools import ask_tools

        (isolated_home / "settings.json").write_text(
            json.dumps({"devswap": {"lastwords": {"mode": "auto"}}})
        )
        _write_valid("s-iv", reason="dev-swap")
        monkeypatch.setattr(
            "ginno_runtime.api.sessions._ensure_session",
            lambda sid: _fake_session(sid, FakeGraph()),
        )
        seen: list[bool] = []

        async def fake_run_stream(ws, graph, config, text, session, agent_id, **kw):
            seen.append(ask_tools._INTERACTIVE.get())
            return "completed"

        import ginno_runtime.api.stream as stream_mod

        monkeypatch.setattr(stream_mod, "_run_stream", fake_run_stream)
        await lastwords.recover_lastwords()
        assert seen == [True], "遗言 auto 续跑回合必须保持交互态（ask_user 可弹卡）"


@pytest.mark.parametrize("calls", [0, 3])
def test_startup_scan_leaves_current_turn_snapshot_untouched(monkeypatch, calls):
    sid = "fresh-turn"
    monkeypatch.setitem(server_shared._RUNNING_TURNS, sid, "ui-turn")
    lastwords.note_turn_start(sid, "engine-turn", "default", input_messages=[],
                              registered_turn_id="ui-turn")
    path = lastwords._path(sid)
    snap = json.loads(path.read_text())
    snap["effort"]["tool_calls"] = calls
    lastwords._write_atomic(path, snap)
    original = path.read_bytes()
    _write_valid("prior-turn", reason="running", effort=_effort(3, 5))
    # Delayed startup scan sees a new turn before its first tool or while in progress.
    assert _kept() == [("prior-turn", "running")]
    assert path.read_bytes() == original
    lastwords.note_turn_end(sid, "engine-turn", interrupted=True)
    server_shared._RUNNING_TURNS.pop(sid)
    lastwords.drop_lastwords("prior-turn")
    assert _kept() == ([(sid, "running")] if calls else [])
    assert path.exists() is bool(calls)


@pytest.mark.parametrize("graceful", [True, False])
async def test_background_only_recovery(monkeypatch, isolated_home, graceful):
    from ginno_runtime.tasks import store
    from ginno_runtime.tasks.registry import TaskRegistry

    sid = "s-idle"
    graph = FakeGraph()
    session = _fake_session(sid, graph)
    monkeypatch.setitem(server_shared._SESSIONS, sid, session)
    monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", lambda key: session)
    monkeypatch.setattr(lastwords, "mode", lambda: "notify")
    records = {
        tid: {"id": tid, "origin_session": sid, "status": "running", "command": "secret",
              "notify": tid != "t_quiet", "detached": tid == "t_done"}
        for tid in ("t_a", "t_b", "t_done", "t_quiet", "t_old")
    }
    records["t_old"]["status"] = "interrupted"
    store.write_index(records)
    store.task_dir("t_done").mkdir(parents=True)
    store.exit_code_path("t_done").write_text("7")
    if graceful:
        assert lastwords.write_lastwords("dev-swap") == 1
        assert lastwords.write_lastwords("signal") == 1
    registry = TaskRegistry()
    registry.start()
    try:
        assert await lastwords.recover_lastwords() == 0
        pending = lastwords.pending_resume_snapshot(sid)
        assert pending["background_only"]
        assert pending["bg_interrupted"] == ["t_a", "t_b"]
        assert pending["bg_finished"] == ["t_done"]
        assert pending["bg_tasks"] == []
        assert "secret" not in json.dumps(pending)
        assert "t_done" in lastwords.render_continuation(pending)
        assert lastwords.list_pending()[0]["bg_interrupted"] == 2
        assert lastwords.dismiss_pending(sid)["ok"]
        assert not lastwords.consume_lastwords()
    finally:
        await registry.stop_all()


async def test_background_merges_into_short_turn_once(monkeypatch, isolated_home):
    from ginno_runtime.tasks import store

    sid = "s-short"
    session = _fake_session(sid, FakeGraph())
    monkeypatch.setitem(server_shared._SESSIONS, sid, session)
    monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", lambda key: session)
    monkeypatch.setattr(lastwords, "mode", lambda: "auto")
    calls = []

    async def resume(session, snap):
        calls.append(snap)
        return "completed"

    monkeypatch.setattr(lastwords, "_run_lastwords_turn", resume)
    _write_valid(sid, turn_id="original", effort={"started_at": time.time(), "tool_calls": 1})
    records = {"t_new": {"origin_session": sid, "status": "interrupted"}}
    store.write_index(records)
    lastwords.record_background_tasks(records, lastwords.REASON_RUNNING)
    assert await lastwords.recover_lastwords() == 1
    assert await lastwords.recover_lastwords() == 0
    assert len(calls) == 1
    assert calls[0]["turn_id"] == "original"
    assert calls[0]["bg_interrupted"] == ["t_new"]


@pytest.mark.parametrize("mode", ["auto", "off"])
async def test_background_auto_uses_only_new_interruptions(monkeypatch, isolated_home, mode):
    from ginno_runtime.tasks import store
    from ginno_runtime.tasks.registry import TaskRegistry

    sid = "s-background"
    monkeypatch.setattr("ginno_runtime.session_meta._find_meta", lambda key: ({"id": key}, "default"))
    monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", lambda key: _fake_session(key, FakeGraph()))
    monkeypatch.setattr(lastwords, "mode", lambda: mode)
    calls = []

    async def resume(session, snap):
        calls.append(lastwords.render_continuation(snap))
        return "completed"

    monkeypatch.setattr(lastwords, "_run_lastwords_turn", resume)
    store.write_index({"t_once": {"id": "t_once", "origin_session": sid, "status": "running"}})
    for _ in range(2):
        registry = TaskRegistry()
        registry.start()
        try:
            await lastwords.recover_lastwords()
        finally:
            await registry.stop_all()
    assert not lastwords.list_pending()
    assert not lastwords.consume_lastwords()
    if mode == "auto":
        assert len(calls) == 1
        assert "t_once" in calls[0] and "先问用户" in calls[0] and "不要重放主回合" in calls[0]
    else:
        assert not calls


async def test_surviving_background_task_keeps_normal_notification(monkeypatch, isolated_home):
    from ginno_runtime.tasks import store

    sid = "s-adopted"
    graph = FakeGraph()
    session = _fake_session(sid, graph)
    monkeypatch.setitem(server_shared._SESSIONS, sid, session)
    monkeypatch.setattr("ginno_runtime.api.sessions._ensure_session", lambda key: session)
    monkeypatch.setattr(lastwords, "mode", lambda: "notify")
    store.write_index({"t_live": {"origin_session": sid, "status": "running", "detached": True}})
    assert lastwords.write_lastwords("signal") == 1
    await lastwords.recover_lastwords()
    assert not graph.updates and not lastwords.list_pending() and not lastwords.consume_lastwords()
