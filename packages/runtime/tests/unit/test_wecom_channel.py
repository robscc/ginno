"""WeCom channel 单元测试：Connector 注册 + 协议层 + WeComTap 帧翻译
（headless，不依赖 langchain/FastAPI —— 与 test_dingtalk_local.py 同样可用
--noconftest 跑）。

覆盖设计（docs/wecom-connector-design.md）：协议帧构造/解析、F3 流式节流
与终态幂等、F4 文本作答与超时 skip、媒体解密、F2 会话映射、在途锁提示。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from pathlib import Path

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime.channels.wecom import protocol as p
from ginno_runtime.channels.wecom.tap import WeComTap, _widget_to_markdown

# ---------------------------------------------------------------- Connector


def test_connector_registered_and_schema():
    from ginno_runtime.connectors.builtin import (
        WeComConnector,
        ensure_builtin_connectors,
    )
    from ginno_runtime.connectors.registry import registry

    ensure_builtin_connectors()
    conn = registry().get("wecom-bot")
    assert isinstance(conn, WeComConnector)
    cfg = conn.config_schema()["properties"]
    for key in ("bot_id", "secret", "allowed_userids", "default_agent_id",
                "session_policy", "ask_timeout_s", "welcome_text"):
        assert key in cfg, key
    assert cfg["secret"]["format"] == "password"
    default = conn.default_config()
    assert default["enabled"] is False
    assert default["session_policy"] == "per_user"


def test_default_agent_field_dropdown(monkeypatch):
    """default_agent_id 是下拉：enum 动态取自 agent registry，"" = 全局默认。"""
    from types import SimpleNamespace

    from ginno_runtime import agents as agents_reg
    from ginno_runtime.connectors.builtin import WeComConnector

    monkeypatch.setattr(agents_reg, "list_agents", lambda: [
        SimpleNamespace(id="dev", name="Dev"),
        SimpleNamespace(id="writer", name="写手"),
        SimpleNamespace(id="bare", name=""),
    ])
    spec = WeComConnector().config_schema()["properties"]["default_agent_id"]
    assert spec["enum"] == ["", "dev", "writer", "bare"]
    labels = spec["x-ginno-enum-labels"]
    assert labels[""] == "Auto (default agent)"
    assert labels["dev"] == "Dev (dev)"
    assert labels["writer"] == "写手 (writer)"
    assert labels["bare"] == "bare"  # 无名 agent 回退显示 id


def test_default_agent_field_degrades_to_text(monkeypatch):
    """agents registry 读炸 → 退回纯文本字段，详情页不受影响。"""
    from ginno_runtime import agents as agents_reg
    from ginno_runtime.connectors.builtin import WeComConnector

    def boom():
        raise RuntimeError("agents dir gone")

    monkeypatch.setattr(agents_reg, "list_agents", boom)
    spec = WeComConnector().config_schema()["properties"]["default_agent_id"]
    assert spec["type"] == "string"
    assert "enum" not in spec


def test_channel_mark_backfill():
    """渠道标记：mark_channel_sessions 存量迁移（幂等、跳过已删会话、
    不 bump updated），mark_channel_meta 认内存条目的 session_id 主键。"""
    from ginno_runtime import paths
    from ginno_runtime.channels.base import mark_channel_sessions
    from ginno_runtime.session_meta import (
        _find_meta,
        _session_meta_upsert,
        mark_channel_meta,
    )

    slug = "default"
    paths.project_sessions_dir(slug).mkdir(parents=True, exist_ok=True)
    _session_meta_upsert(slug, {"id": "old1", "title": "存量会话"})
    assert mark_channel_sessions("wecom", ["old1", "nosuch"]) == 1
    m, found_slug = _find_meta("old1")
    assert m["type"] == "channel" and m["channel"] == "wecom"
    assert found_slug == slug
    assert "updated" not in m  # touch=False：补标记不动侧栏排序
    # 幂等 + 已删除会话忽略
    assert mark_channel_sessions("wecom", ["old1", "nosuch"]) == 0
    # 内存条目（主键 session_id）同样可标
    mem = {"session_id": "old1"}
    mark_channel_meta(mem, "wecom")
    assert mem["type"] == "channel" and mem["channel"] == "wecom"


def test_ensure_channel_session_deleted_id_falls_through(monkeypatch):
    """桌面端删除渠道会话后映射表仍指向旧 id：meta 已不在时回落新建
    （渠道「删了再聊」应自愈开新会话，而不是报「会话创建失败」）；
    meta 还在但重建失败（模型/凭证问题）时维持报错，不静默换新会话。"""
    import ginno_runtime.api.sessions as sessions_mod
    import ginno_runtime.session_meta as session_meta
    from ginno_runtime.channels.base import ensure_channel_session

    async def fake_create(req):
        return {"session_id": "new1"}

    monkeypatch.setattr(sessions_mod, "create_session", fake_create)
    # 已删除路径：_ensure_session 找不到、meta 也没有 → 新建
    monkeypatch.setattr(sessions_mod, "_ensure_session",
                        lambda sid: {"session_id": sid} if sid == "new1" else None)
    monkeypatch.setattr(session_meta, "_find_meta", lambda sid: None)
    session, sid = asyncio.run(ensure_channel_session("ghost", channel="wecom"))
    assert sid == "new1" and session == {"session_id": "new1"}

    # meta 还在但重建失败：维持报错，返回旧 id 便于日志定位
    monkeypatch.setattr(session_meta, "_find_meta", lambda sid: ({"id": "ghost"}, "default"))
    session, sid = asyncio.run(ensure_channel_session("ghost", channel="wecom"))
    assert session is None and sid == "ghost"


def test_notify_session_deleted_unbinds_and_pushes(tmp_path: Path):
    """桌面端删除渠道会话 → 解绑该 session 的全部映射并逐 chat 推送提示；
    client 断开时只解绑不发送；未绑定的 session 不发不报。"""
    ad = _make_adapter(tmp_path, {})
    ad._mapper.bind(user_id="zhang", chat_id="czhang", ginno_session="gone1")
    ad._mapper.bind(user_id="lisi", chat_id="wrChat1", ginno_session="gone1")
    ad._mapper.bind(user_id="wang", chat_id="wrChat2", ginno_session="keep1")
    asyncio.run(ad.notify_session_deleted("gone1"))
    # 只解绑目标 session，其余映射保留
    assert ad._mapper.get(user_id="wang", chat_id="wrChat2") == "keep1"
    assert ad._mapper.chats_for("gone1") == []
    assert {cid for cid, _ in ad.client.pushes} == {"czhang", "wrChat1"}
    assert all("已在桌面端删除" in c for _, c in ad.client.pushes)
    # 未绑定 session：无映射即无动作
    ad.client.pushes.clear()
    asyncio.run(ad.notify_session_deleted("never-bound"))
    assert ad.client.pushes == []
    # client 断开：只解绑，不发送、不抛
    ad2 = _make_adapter(tmp_path / "b", {})
    ad2._mapper.bind(user_id="zhang", chat_id="czhang", ginno_session="gone1")
    ad2.client = None
    asyncio.run(ad2.notify_session_deleted("gone1"))
    assert ad2._mapper.chats_for("gone1") == []


def test_notify_channel_session_deleted_no_adapter(monkeypatch, caplog):
    """渠道未启用/无适配器时 base 反向通知静默跳过，不抛。"""
    import ginno_runtime.connectors.builtin as builtin_mod
    from ginno_runtime.channels.base import notify_channel_session_deleted

    looked_up: list[str | None] = []

    def _lookup(ch):
        looked_up.append(ch)
        return None

    monkeypatch.setattr(builtin_mod, "channel_adapter", _lookup)
    # 必须「静默跳过」而不是「吞掉一次异常」：不得抛，也不得留下失败日志。
    with caplog.at_level(logging.ERROR):
        asyncio.run(notify_channel_session_deleted("wecom", "nosuch"))
        asyncio.run(notify_channel_session_deleted(None, "x"))
        asyncio.run(notify_channel_session_deleted("nosuch-channel", "x"))
    # 空渠道名在查找前就返回；其余按名查找、拿到 None 即止。
    assert looked_up == ["wecom", "nosuch-channel"]
    assert not [r for r in caplog.records if r.getMessage().startswith("channel_delete_notice")]


def test_connector_apply_config_disabled_is_noop(monkeypatch):
    """enabled=False 且凭证齐全（否则本来就是未启用态）→ 不新建、不启动适配器。

    替身放在适配器类的 start/stop（网络边界）：start 被调即红。
    """
    import ginno_runtime.connectors.builtin as builtin_mod
    from ginno_runtime.channels.wecom.adapter import WeComChannelAdapter
    from ginno_runtime.connectors.builtin import WeComConnector

    started: list[dict] = []
    monkeypatch.setattr(builtin_mod, "_wecom_adapter", None)
    monkeypatch.setattr(WeComChannelAdapter, "start", _spy_start(started))
    asyncio.run(WeComConnector().apply_config({"enabled": False, "bot_id": "b", "secret": "s"}))
    assert started == [], "禁用配置不得启动适配器"
    assert builtin_mod.channel_adapter("wecom") is None


def test_connector_apply_config_disabled_stops_running_adapter(monkeypatch):
    """关闭开关时，正在运行的适配器被停掉一次并从单例摘除。"""
    import ginno_runtime.connectors.builtin as builtin_mod
    from ginno_runtime.channels.wecom.adapter import WeComChannelAdapter
    from ginno_runtime.connectors.builtin import WeComConnector

    started: list[dict] = []
    monkeypatch.setattr(WeComChannelAdapter, "start", _spy_start(started))
    running = _Stopped()
    monkeypatch.setattr(builtin_mod, "_wecom_adapter", running)
    asyncio.run(WeComConnector().apply_config({"enabled": False, "bot_id": "b", "secret": "s"}))
    assert running.stops == 1
    assert builtin_mod.channel_adapter("wecom") is None
    assert started == []


async def _spy_start(started: list[dict]):
    def _start(self, cfg):
        started.append(cfg)

    return _start


class _Stopped:
    def __init__(self) -> None:
        self.stops = 0

    async def stop(self) -> None:
        self.stops += 1


def test_notify_turn_reply_pushes_to_bound_chats(tmp_path: Path):
    """无 tap 的 turn（子代理回传 / worker digest / 任务注入）收口补推：
    绑定该 session 的全部 chat 各收一条 📬 markdown；空文本/未绑定不投；
    超长截断；client 断开不发不抛。"""
    ad = _make_adapter(tmp_path, {})
    ad._mapper.bind(user_id="zhang", chat_id="czhang", ginno_session="sub1")
    ad._mapper.bind(user_id="lisi", chat_id="wrChat1", ginno_session="sub1")
    asyncio.run(ad.notify_turn_reply("sub1", "订阅的任务已完成：结论 A"))
    assert {cid for cid, _ in ad.client.pushes} == {"czhang", "wrChat1"}
    assert all(c.startswith("📬") for _, c in ad.client.pushes)
    assert all("结论 A" in c for _, c in ad.client.pushes)
    # 超长截断（📬 + 4000 字上限）
    ad.client.pushes.clear()
    asyncio.run(ad.notify_turn_reply("sub1", "x" * 9000))
    assert 0 < max(len(c) for _, c in ad.client.pushes) <= 4100
    # 空文本 / 未绑定 session：不投
    ad.client.pushes.clear()
    asyncio.run(ad.notify_turn_reply("sub1", "   "))
    asyncio.run(ad.notify_turn_reply("never-bound", "hi"))
    assert ad.client.pushes == []
    # client 断开：不发不抛
    ad.client = None
    asyncio.run(ad.notify_turn_reply("sub1", "hi"))


def test_relay_channel_reply_gates(monkeypatch):
    """base.relay_channel_reply 的闸门：空文本不投；非 channel 会话不投；
    流上有 ChannelTap（适配器驱动的正常轮）不重投；channel 会话无 tap 才
    经适配器 notify_turn_reply 主动推送（keep_edc84fe53d 事故的回归）。"""
    import ginno_runtime.connectors.builtin as builtin_mod
    import ginno_runtime.server_shared as server_shared
    import ginno_runtime.session_meta as session_meta
    from ginno_runtime.channels.base import ChannelTap, relay_channel_reply

    calls: list[tuple[str, str]] = []

    class _Ad:
        async def notify_turn_reply(self, sid: str, text: str) -> None:
            calls.append((sid, text))

    monkeypatch.setattr(builtin_mod, "channel_adapter", lambda ch: _Ad())
    monkeypatch.setattr(
        session_meta, "_find_meta",
        lambda sid: ({"id": sid, "type": "channel", "channel": "wecom"}, "default"))

    sid = "chsub1"
    server_shared._SESSION_WS[sid] = []
    try:
        asyncio.run(relay_channel_reply(sid, "   "))  # 空文本
        assert calls == []
        asyncio.run(relay_channel_reply(sid, "结论 A"))  # channel 会话 + 无 tap → 投
        assert calls == [(sid, "结论 A")]
        calls.clear()
        server_shared._SESSION_WS[sid] = [ChannelTap()]  # tap 在流上 → tap 已转送
        asyncio.run(relay_channel_reply(sid, "结论 B"))
        assert calls == []
        calls.clear()
        server_shared._SESSION_WS[sid] = []  # 非 channel 会话 → 不投
        monkeypatch.setattr(
            session_meta, "_find_meta",
            lambda sid: ({"id": sid, "type": None}, "default"))
        asyncio.run(relay_channel_reply(sid, "结论 C"))
        assert calls == []
    finally:
        server_shared._SESSION_WS.pop(sid, None)


# ---------------------------------------------------------------- protocol


def test_frame_and_stream_body():
    f = p.frame(p.CMD_SUBSCRIBE, {"bot_id": "b", "secret": "s"})
    assert f["cmd"] == p.CMD_SUBSCRIBE
    assert f["headers"]["req_id"].startswith("aibot_subscribe_")
    body = p.stream_body("sid", "你好", finish=True)
    assert body == {"msgtype": "stream",
                    "stream": {"id": "sid", "content": "你好", "finish": True}}
    assert "finish" not in p.stream_body("sid", "hi")


def test_parse_frame_ack_and_callback():
    ack = p.parse_frame(json.dumps(
        {"headers": {"req_id": "r1"}, "errcode": 0, "errmsg": "ok"}))
    assert ack["errcode"] == 0 and ack["cmd"] is None
    cb = p.parse_frame(json.dumps({
        "cmd": "aibot_msg_callback", "headers": {"req_id": "r2"},
        "body": {"msgid": "m", "msgtype": "text"}}))
    assert cb["cmd"] == p.CMD_MSG_CALLBACK and cb["errcode"] is None
    assert p.parse_frame("not json") == {}
    assert p.parse_frame("[1,2]") == {}


def test_message_helpers():
    body = {
        "msgtype": "text", "chattype": "group", "chatid": "wrChat",
        "from": {"userid": "zhang"}, "text": {"content": "@Ginno 你好"},
        "compat_info": {"source": "channel"},
    }
    assert p.msg_user_id(body) == "zhang"
    assert p.msg_chat_key(body) == "wrChat"
    assert p.msg_chat_key({"from": {"userid": "zhang"}}) == "zhang"
    assert p.msg_is_channel(body) is True
    assert p.is_mention_text("@Ginno 你好") is True
    assert p.strip_mention_prefix("@Ginno @Bot 帮我查天气") == "帮我查天气"
    # 群聊 @ 后的分隔符是 U+2005 窄空格，不是 ASCII 空格
    assert p.strip_mention_prefix("@Ginno 查下天气") == "查下天气"
    assert p.is_mention_text("@Ginno 查下天气") is True
    assert p.strip_mention_prefix("普通消息") == "普通消息"
    assert p.extract_text(body) == "@Ginno 你好"
    text, image = p.extract_mixed({"mixed": {"msg_item": [
        {"msgtype": "text", "text": {"content": "看这张"}},
        {"msgtype": "image", "image": {"url": "https://x", "aeskey": "k"}},
    ]}})
    assert text == "看这张" and image == {"url": "https://x", "aeskey": "k"}


def test_parse_answer():
    skip = p.parse_answer("跳过", ["A", "B"])
    assert skip["skip"] is True
    opt = p.parse_answer("2", ["A", "B"])
    assert opt["option_index"] == 1 and opt["answer"] == "B"
    free = p.parse_answer("随便都行", ["A", "B"])
    assert free["answer"] == "随便都行" and free["option_index"] is None
    oob = p.parse_answer("9", ["A", "B"])
    assert oob["answer"] == "9"  # 越界数字按自由文本


def test_parse_multi_answer_validates_each_question():
    questions = [{"options": ["A", "B"], "allow_free_text": False}, {}]
    assert p.parse_multi_answer("2：123\n1、B", questions) == [
        {"answer": "B", "option_index": 1, "skip": False},
        {"answer": "123", "option_index": None, "skip": False},
    ]
    assert p.parse_multi_answer("跳过", questions) == [
        {"answer": "", "option_index": None, "skip": True},
        {"answer": "", "option_index": None, "skip": True},
    ]
    for invalid in ("1. B", "1. B\n1. A", "1. B\n3. 晚上", "1. 9\n2. 晚上",
                    "1. 随便\n2. 晚上"):
        assert p.parse_multi_answer(invalid, questions) is None


# ---------------------------------------------------------------- sessions


def test_session_mapper_roundtrip(tmp_path: Path):
    from ginno_runtime.channels.wecom.sessions import SessionMapper

    m = SessionMapper(tmp_path / "mappings.json")
    m.load()
    assert m.get(user_id="u1", chat_id="c1") is None
    m.bind(user_id="u1", chat_id="c1", ginno_session="s1", nick="张三")
    m.bind(user_id="u1", chat_id="c1", ginno_session="s2")  # upsert
    assert m.get(user_id="u1", chat_id="c1") == "s2"
    m.unbind("s2")
    assert m.get(user_id="u1", chat_id="c1") is None
    # 损坏文件重建
    (tmp_path / "m2.json").write_text("{broken", encoding="utf-8")
    m2 = SessionMapper(tmp_path / "m2.json")
    m2.load()
    assert m2.all() == []


# ---------------------------------------------------------------- media


def test_decrypt_media_roundtrip():
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from ginno_runtime.channels.wecom.media import decrypt_media

    key = base64.b64encode(b"k" * 32).decode()
    plain = b"hello wecom file" * 10
    pad_len = 16 - len(plain) % 16
    padded = plain + bytes([pad_len]) * pad_len
    enc = Cipher(algorithms.AES(b"k" * 32), modes.CBC(b"k" * 16)).encryptor()
    data = enc.update(padded) + enc.finalize()
    assert decrypt_media(data, key) == plain
    # 未加密内容兜底：不是合法填充时原样返回
    assert decrypt_media(b"\x01\x02\x03", key) == b"\x01\x02\x03"
    # 真机 aeskey 形状（2026-10-28 实录 Incorrect padding）：无填充 43 字符、
    # 以及 URL-safe 字母表——_b64decode_loose 归一化后照常解密。
    assert decrypt_media(data, key.rstrip("=")) == plain
    urlsafe = key.rstrip("=").replace("+", "-").replace("/", "_")
    assert decrypt_media(data, urlsafe) == plain


# ---------------------------------------------------------------- fakes


class FakeClient:
    def __init__(self):
        self.responds: list[tuple[str, dict]] = []
        self.pushes: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, str]] = []
        self.sent_files: list[tuple[str, str]] = []
        self.fail_media_send = False

    async def respond(self, req_id: str, body: dict) -> dict:
        self.responds.append((req_id, body))
        return {}

    async def respond_welcome(self, req_id: str, content: str) -> dict:
        self.responds.append((req_id, {"msgtype": "text",
                                       "text": {"content": content}}))
        return {}

    async def send_markdown(self, chatid: str, content: str) -> dict:
        self.pushes.append((chatid, content))
        return {}

    async def send_image(self, req_id: str, media_id: str) -> dict:
        if self.fail_media_send:
            raise RuntimeError("send_image boom")
        self.sent_images.append((req_id, media_id))
        return {}

    async def send_file(self, req_id: str, media_id: str) -> dict:
        if self.fail_media_send:
            raise RuntimeError("send_file boom")
        self.sent_files.append((req_id, media_id))
        return {}


class FakeAdapter:
    """tap 依赖的最小 adapter 面（client / config / 待答登记）。"""

    def __init__(self, config=None):
        self.config = config or {"ask_timeout_s": 600}
        self.client = FakeClient()
        self.pending: dict[str, dict] = {}
        self.answered: dict[str, dict] = {}

    async def register_pending_question(
        self, chat_key, session_id, qid, options, *, questions=None, proactive=False,
    ):
        pending = {"session_id": session_id, "question_id": qid, "options": options,
                   "questions": questions or []}
        self.pending[chat_key] = pending
        return pending

    async def unregister_pending_question(self, chat_key, pending):
        if self.pending.get(chat_key) is pending:
            self.pending.pop(chat_key, None)
            return True
        return False

    def mark_question_answered(self, chat_key, *, qid="", session_id="",
                               answer="", skip=False, raw="", answered_by="user"):
        self.answered[chat_key] = {
            "qid": qid, "session_id": session_id, "answer": answer,
            "skip": skip, "raw": raw, "answered_by": answered_by,
            "answered_at": time.time(),
        }


def _frame(event: str, **data) -> str:
    return json.dumps({"event": event, **data}, ensure_ascii=False)


# ---------------------------------------------------------------- F3 流式


async def test_tap_streams_and_finalizes_once():
    ad = FakeAdapter()
    tap = WeComTap(ad, "req1", "u1", "stream1")
    tap.session_id = "sess1"
    for i in range(3):
        await tap.send_text(_frame("token.delta", content=f"段落{i}。"))
    # 首批立即流出（紧接占位帧），其余进节流窗口
    assert len(ad.client.responds) == 1
    assert "段落0" in ad.client.responds[0][1]["stream"]["content"]
    await tap.close()  # 终态 flush + finish 定格，且幂等
    streams = [b["stream"] for _, b in ad.client.responds]
    assert len(ad.client.responds) == 3  # 首批 + 收尾全量 + finish
    final = streams[-1]
    assert final["finish"] is True and final["id"] == "stream1"
    assert "段落0" in final["content"] and "段落2" in final["content"]
    assert ad.client.pushes == []


async def test_tap_progress_section_streams_and_clears():
    """P1 进展区：thinking/tool 帧进引用块随流更新；正文出现收思考行；
    终稿（finish 帧）只留正文，不带进展区。"""
    ad = FakeAdapter()
    tap = WeComTap(ad, "req1", "u1", "stream1")
    tap.session_id = "sess1"
    await tap.send_text(_frame("tool.start", name="read_file", id="t1"))
    # 首个进展事件立即出帧（_last_flush 初值 -inf）
    mid = [b for _, b in ad.client.responds if b.get("stream")]
    assert any("> 🔧 检查文件：read_file" in s["stream"]["content"] for s in mid)
    tap._last_flush = float("-inf")  # 测试便利：绕过节流窗口看中间帧
    await tap.send_text(_frame("tool.end", id="t1", content="共 120 行\n第二行"))
    mid = [b for _, b in ad.client.responds if b.get("stream")]
    # 结果摘要只取首行
    assert any("✔ read_file：共 120 行" in s["stream"]["content"]
               for s in mid if not s["stream"].get("finish"))
    await tap.send_text(_frame("token.delta", content="结论如下"))
    await tap.close()
    streams = [b["stream"] for _, b in ad.client.responds]
    final = streams[-1]
    assert final["finish"] is True
    assert "结论如下" in final["content"]
    assert "🔧" not in final["content"] and "🧠" not in final["content"]


async def test_tap_stream_deadline_falls_back_to_push(monkeypatch):
    """超过 9.5 分钟安全线：强制 finish，残余增量走主动推送。"""
    ad = FakeAdapter()
    tap = WeComTap(ad, "req1", "u1", "stream1")
    # 把起点拨回 10 分钟前，强制触发安全线
    tap._t0 = tap._t0 - (p.STREAM_SAFE_S + 60)
    await tap.send_text(_frame("token.delta", content="很长的输出"))
    # 安全线已强制 finish；此后到达的增量走主动推送缓冲
    await tap.send_text(_frame("token.delta", content="，这是残余部分"))
    await tap.close()
    finishes = [b for _, b in ad.client.responds if b.get("stream", {}).get("finish")]
    assert len(finishes) == 1
    assert "内容较长" in finishes[0]["stream"]["content"]
    assert ad.client.pushes and "残余部分" in ad.client.pushes[0][1]


# ---------------------------------------------------------------- F4 问题


async def test_tap_question_registers_pending_and_timeout_skip(monkeypatch):
    pytest.importorskip("langchain_core")
    ad = FakeAdapter({"ask_timeout_s": 0.05})
    tap = WeComTap(ad, "req1", "u1", "stream1")
    tap.session_id = "sess1"

    resumed: list[tuple[str, dict]] = []

    import ginno_runtime.server_shared as shared

    shared._PENDING_RESUME.add("sess1")
    shared._PENDING_KIND["sess1"] = "user_question"

    import ginno_runtime.api.stream.resume as resume_mod

    monkeypatch.setattr(resume_mod, "_spawn_resume_task",
                        lambda sid, val, cfg: resumed.append((sid, val)))
    try:
        await tap.send_text(_frame(
            "user.question", id="q1", question="选哪个？", header="选择",
            options=["A", "B"], allow_free_text=True))
        # 问题文本进入流（force flush）+ 待答登记
        assert ad.pending["u1"]["options"] == ["A", "B"]
        assert any("1. A" in b["stream"]["content"] for _, b in ad.client.responds)
        await asyncio.sleep(0.12)  # 超过 ask_timeout_s
        assert resumed and resumed[0][1]["skip"] is True
        assert "u1" not in ad.pending
        # 超时跳过 = 已答（wecom_timeout）：渠道墓碑落地，晚到的企微
        # 回复将命中墓碑被消化而非开新 turn。
        assert ad.answered["u1"]["answered_by"] == "wecom_timeout"
        assert ad.answered["u1"]["skip"] is True
    finally:
        shared._PENDING_RESUME.discard("sess1")
        shared._PENDING_KIND.pop("sess1", None)


# ---------------------------------------------------------------- 降级渲染


def test_widget_to_markdown():
    md = _widget_to_markdown({"kind": "stat_list", "data": {
        "title": "状态", "items": [
            {"label": "调研", "value": "完成", "status": "done"},
            {"label": "实现", "value": "进行中", "status": "running"},
        ]}})
    assert "状态" in md and "✅" in md and "⏳" in md
    assert _widget_to_markdown({"kind": "unknown"}) == ""


def test_tap_ignores_noise_frames():
    ad = FakeAdapter()
    tap = WeComTap(ad, "req1", "u1", "stream1")
    # thinking.delta/tool.* 已升级为 P1 进展区事件（见
    # test_tap_progress_section_streams_and_clears）；这里只覆盖纯噪音帧
    for ev in ("keepalive", "artifacts.changed", "run.bind",
               "preview.invalidate"):
        asyncio.run(tap.send_text(_frame(ev, content="x", name="bash")))
    assert ad.client.responds == [] and ad.client.pushes == []


# ---------------------------------------------------------------- client


class _FakeWS:
    """假 websocket：send 订阅帧后异步回 ack（模拟服务端，覆盖 recv 先行的
    时序——回归 2026-10-28 订阅死锁：recv 循环晚于 ack 等待则超时）。"""

    def __init__(self, subscribe_errcode: int = 0):
        self._subscribe_errcode = subscribe_errcode
        self._incoming: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, payload: str) -> None:
        frame = json.loads(payload)
        if frame["cmd"] == p.CMD_SUBSCRIBE:
            ack = {"headers": {"req_id": frame["headers"]["req_id"]},
                   "errcode": self._subscribe_errcode,
                   "errmsg": "ok" if self._subscribe_errcode == 0 else "bad secret"}
            self._incoming.put_nowait(json.dumps(ack))

    async def recv(self) -> str:
        return await self._incoming.get()

    async def close(self) -> None:
        pass


async def test_client_subscribe_ack_correlation(monkeypatch):
    import ginno_runtime.channels.wecom.client as client_mod

    sent: list[dict] = []

    class _RecordingWS(_FakeWS):
        async def send(self, payload: str) -> None:
            sent.append(json.loads(payload))
            await super().send(payload)

    ws = _RecordingWS()

    async def fake_connect(*a, **kw):
        return ws

    monkeypatch.setattr("websockets.connect", fake_connect)
    client = client_mod.WecomClient("bot", "sec")
    await client.connect_subscribe()
    # Subscribe handshake: exactly one frame on the wire, carrying the
    # credentials; the ack (keyed by req_id) drained the pending table —
    # it did not time out and leave a dangling future behind.
    assert [f["cmd"] for f in sent] == [p.CMD_SUBSCRIBE]
    assert sent[0]["body"] == {"bot_id": "bot", "secret": "sec"}
    assert client._pending == {}
    # A successful subscribe leaves a LIVE connection: background recv loop
    # (started before the ack wait) and heartbeat both running.
    assert client._recv_task is not None and not client._recv_task.done()
    assert client._heartbeat_task is not None
    assert client._closed is False and client._ws is ws
    await client.close()
    assert client._closed is True and client._ws is None
    assert client._heartbeat_task is None


async def test_client_subscribe_rejects_credentials(monkeypatch):
    import ginno_runtime.channels.wecom.client as client_mod

    async def fake_connect(*a, **kw):
        return _FakeWS(subscribe_errcode=40001)

    monkeypatch.setattr("websockets.connect", fake_connect)
    client = client_mod.WecomClient("bot", "bad")
    with pytest.raises(client_mod.WecomAuthError):
        await client.connect_subscribe()


# ---- 出站代理：系统代理须生效（2026-12-03 渠道「重连中」不恢复）--------------


def _seed_loopback_only_env(monkeypatch):
    """复刻包初始化后的环境：只有 no_proxy 种子，没有任何 *_PROXY 变量。"""
    for key in ("http_proxy", "https_proxy", "ws_proxy", "wss_proxy",
                "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "WS_PROXY",
                "WSS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")


def _capture_connect(monkeypatch):
    """替换 websockets.connect，返回 (捕获到的 kwargs 列表, 假 ws)。"""
    import ginno_runtime.channels.wecom.client as client_mod

    captured: list[dict] = []

    async def fake_connect(url, **kw):
        captured.append(kw)
        return _FakeWS()

    monkeypatch.setattr("websockets.connect", fake_connect)
    return captured


def test_resolve_proxy_uses_system_proxy_when_only_no_proxy_seeded(monkeypatch):
    """回归：包初始化写入 no_proxy 后 getproxies() 只剩 {'no': 'direct'}，
    库自动发现 → 直连。系统代理（Clash 7890）必须被采用。"""
    from ginno_runtime.channels.wecom.client import resolve_proxy

    _seed_loopback_only_env(monkeypatch)
    monkeypatch.setattr(
        "urllib.request.getproxies_macosx_sysconf",
        lambda: {"http": "http://127.0.0.1:7890",
                 "https": "http://127.0.0.1:7890"}, raising=False)
    # 前提：库的自动发现在此环境下确实失明（否则本测试没有覆盖到问题）
    from urllib.request import getproxies
    assert "https" not in getproxies()

    assert resolve_proxy("wss://openws.work.weixin.qq.com") == "http://127.0.0.1:7890"


def test_resolve_proxy_env_vars_still_win(monkeypatch):
    """用户显式设置的 HTTPS_PROXY 优先于系统代理（与 httpx/curl 语义一致）。"""
    from ginno_runtime.channels.wecom.client import resolve_proxy

    _seed_loopback_only_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.2:3128")
    monkeypatch.setattr(
        "urllib.request.getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"}, raising=False)
    assert resolve_proxy("wss://openws.work.weixin.qq.com") == "http://10.0.0.2:3128"


def test_resolve_proxy_off_switch_means_direct(monkeypatch):
    """设置页「使用系统代理」关闭 → 直连（None），不读系统配置。"""
    from ginno_runtime.channels.wecom import client as client_mod

    _seed_loopback_only_env(monkeypatch)
    monkeypatch.setattr("ginno_runtime.providers.use_system_proxy", lambda: False)
    called = []
    monkeypatch.setattr(
        "urllib.request.getproxies_macosx_sysconf",
        lambda: called.append(1) or {"https": "http://127.0.0.1:7890"}, raising=False)
    assert client_mod.resolve_proxy("wss://openws.work.weixin.qq.com") is None
    assert called == []


def test_resolve_proxy_no_system_proxy_means_direct(monkeypatch):
    """系统未配代理 → None（直连），不凭空造出代理。"""
    from ginno_runtime.channels.wecom.client import resolve_proxy

    _seed_loopback_only_env(monkeypatch)
    monkeypatch.setattr("urllib.request.getproxies_macosx_sysconf", lambda: {}, raising=False)
    assert resolve_proxy("wss://openws.work.weixin.qq.com") is None


async def test_connect_subscribe_passes_resolved_proxy_to_websockets(monkeypatch):
    """接线回归：connect_subscribe 必须把解析结果显式传给 websockets.connect
    （漏传即回到库的自动发现 → 直连）。"""
    import ginno_runtime.channels.wecom.client as client_mod

    _seed_loopback_only_env(monkeypatch)
    monkeypatch.setattr(
        "urllib.request.getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"}, raising=False)
    captured = _capture_connect(monkeypatch)

    client = client_mod.WecomClient("bot", "sec")
    await client.connect_subscribe()
    try:
        assert len(captured) == 1
        assert captured[0]["proxy"] == "http://127.0.0.1:7890"
    finally:
        await client.close()


# ---------------------------------------------------------------- adapter 路由


def _make_adapter(tmp_path: Path, config: dict | None = None):
    from ginno_runtime.channels.wecom.adapter import WeComChannelAdapter
    from ginno_runtime.channels.wecom.sessions import SessionMapper

    ad = WeComChannelAdapter()
    ad.config = config or {}
    ad.client = FakeClient()
    mapper = SessionMapper(tmp_path / "m.json")
    mapper.load()
    ad._mapper = mapper
    return ad


def _msg_body(text: str = "你好", *, chattype: str = "single", **extra) -> dict:
    body = {
        "msgid": "m1", "msgtype": "text", "chattype": chattype,
        "from": {"userid": "zhang"}, "text": {"content": text},
    }
    body.update(extra)
    return body


def _frame_of(req_id: str = "req1") -> dict:
    return {"cmd": p.CMD_MSG_CALLBACK, "headers": {"req_id": req_id}, "body": {}}


def test_adapter_routes_text_to_turn(tmp_path: Path, monkeypatch):
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {"session_policy": "per_user"})
    turns: list[dict] = []

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default",
                 "graph": None}, None)

    async def fake_run(session, text, tap, **kw):
        turns.append({"session": session, "text": text, "tap": tap, **kw})
        tap.session_id = session["session_id"]

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "run_channel_turn", fake_run)
    asyncio.run(ad.handle_msg(_msg_body("@Ginno 查下天气"), _frame_of()))
    assert turns and turns[0]["text"] == "查下天气"
    assert turns[0]["usage_source"] == "wecom"
    # 占位首帧已发（5 秒时限路径）
    assert ad.client.responds and ad.client.responds[0][1]["msgtype"] == "stream"


async def test_adapter_busy_lock_finishes_placeholder(tmp_path: Path, monkeypatch):
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    lock = asyncio.Lock()

    async def locked():
        async with lock:
            await asyncio.sleep(0.2)

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    holder = asyncio.create_task(locked())
    await asyncio.sleep(0.02)
    ad._session_locks["sess1"] = lock
    await ad.handle_msg(_msg_body(), _frame_of())
    finishes = [b for _, b in ad.client.responds
                if b.get("stream", {}).get("finish")]
    assert finishes and "上一轮仍在进行中" in finishes[0]["stream"]["content"]
    await holder


async def test_adapter_busy_running_turn_steers(tmp_path: Path, monkeypatch):
    """在途（RUNNING_TURNS 有、未停车）时新消息 → steer 注入而非提示：
    与桌面 composer 同一队列（steer_enqueue），IM 侧收「已追加」回执。"""
    pytest.importorskip("langchain_core")
    from ginno_runtime import server_shared as shared

    ad = _make_adapter(tmp_path, {})
    lock = asyncio.Lock()

    async def locked():
        async with lock:
            await asyncio.sleep(0.2)

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    # 活 turn：占用锁 + RUNNING_TURNS 登记（run_channel_turn 的早武装）
    holder = asyncio.create_task(locked())
    await asyncio.sleep(0.02)
    ad._session_locks["sess1"] = lock
    monkeypatch.setitem(shared._RUNNING_TURNS, "sess1", "turn-live")
    await ad.handle_msg(_msg_body("@Ginno 顺便也看下Y"), _frame_of())
    finishes = [b for _, b in ad.client.responds
                if b.get("stream", {}).get("finish")]
    assert finishes and "已追加到当前任务" in finishes[0]["stream"]["content"]
    drained = shared.steer_drain("sess1")
    assert len(drained) == 1
    assert drained[0]["text"] == "顺便也看下Y"
    assert drained[0]["turn_id"] == "turn-live"
    assert drained[0]["origin"] == "channel"
    assert drained[0]["steer_id"] and drained[0]["steer_id"] != "turn-live"
    await holder


async def test_adapter_salvage_redelivers_as_push_turn(tmp_path: Path, monkeypatch):
    """run_channel_turn 返回未吸收追加 → 主动告知 + push_only tap 转新 turn
    （结果走 send_markdown 主动推送，第二级不再递归）。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    calls: list[dict] = []

    async def fake_run(session, text, tap, **kw):
        calls.append({"text": text, "tap": tap,
                      "usage_source": kw.get("usage_source")})
        # 第一次（消息 turn）返回未吸收追加；补投 turn 返回空
        return ["哦不 讲10个"] if kw.get("usage_source") == "wecom" else []

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "run_channel_turn", fake_run)
    await ad.handle_msg(_msg_body("@Ginno 讲5个笑话"), _frame_of())
    assert len(calls) == 2
    assert calls[0]["usage_source"] == "wecom"
    assert calls[1]["usage_source"] == "wecom_salvage"
    assert calls[1]["text"] == "哦不 讲10个"
    from ginno_runtime.channels.wecom.tap import WeComTap
    assert isinstance(calls[1]["tap"], WeComTap)
    assert calls[1]["tap"]._stream_done is True  # push_only：全程主动推送
    pushes = [c for _, c in ad.client.pushes]
    assert any("已自动转为新任务" in str(c) for c in pushes)


async def test_adapter_media_image_injects_multimodal(tmp_path: Path, monkeypatch):
    """入站图片：落盘 attached_files（工具路径）+ images 多模态载荷（composer
    同款，模型直接看到像素）。非图片格式回落 None（纯附件行为）。"""
    pytest.importorskip("langchain_core")
    from ginno_runtime.channels.base import image_payload_from_bytes
    from ginno_runtime.channels.wecom import media as media_mod

    ad = _make_adapter(tmp_path, {})
    got: list[dict] = []

    async def fake_run(session, text, tap, **kw):
        got.append({"text": text, "attached": kw.get("attached_files"),
                    "images": kw.get("images")})
        return []

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    async def fake_download(url, aeskey, http):
        return b"\x89PNG-fake", "shot.png"

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "run_channel_turn", fake_run)
    monkeypatch.setattr(media_mod, "download_media", fake_download)
    monkeypatch.setattr(adapter_mod.paths, "session_files_dir",
                        lambda slug, sid: tmp_path / "sf")
    await ad._dispatch_media(
        "req9", "ck1", "u1", {"msgid": "img1", "image": {"url": "https://x"}},
        "image")
    assert got and got[0]["attached"]
    assert got[0]["attached"][0]["kind"] == "image"
    assert got[0]["images"] and got[0]["images"][0]["media_type"] == "image/png"
    assert got[0]["images"][0]["data"] == base64.b64encode(b"\x89PNG-fake").decode()
    # helper：不可识别扩展名 / 超限 → None（回落纯 attached_files）
    assert image_payload_from_bytes(b"x", "a.bin") is None
    assert image_payload_from_bytes(b"x" * (8 * 1024 * 1024 + 1), "a.png") is None
    # 魔数嗅探优先：.png 名下的 JPEG 字节按 image/jpeg 上报（vision API
    # 会校验 mime 与字节一致）
    assert image_payload_from_bytes(b"\xff\xd8\xff\xe0jpg", "a.png")[0][
        "media_type"] == "image/jpeg"
    assert image_payload_from_bytes(b"\x89PNG-rest", "noext")[0][
        "media_type"] == "image/png"


def test_adapter_pending_question_short_circuits(tmp_path: Path, monkeypatch):
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    ad._pending_q["zhang"] = {"session_id": "sess1", "question_id": "q1",
                              "options": ["A", "B"]}
    resumed: list[tuple[str, dict]] = []

    import ginno_runtime.server_shared as shared

    shared._PENDING_RESUME.add("sess1")
    shared._PENDING_KIND["sess1"] = "user_question"

    import ginno_runtime.api.stream.resume as resume_mod

    monkeypatch.setattr(resume_mod, "_spawn_resume_task",
                        lambda sid, val, cfg: resumed.append((sid, val)))
    try:
        asyncio.run(ad.handle_msg(_msg_body("2"), _frame_of()))
    finally:
        shared._PENDING_RESUME.discard("sess1")
        shared._PENDING_KIND.pop("sess1", None)
    assert resumed and resumed[0][0] == "sess1"
    assert resumed[0][1]["option_index"] == 1
    assert ad.client.responds == []  # 作答不开新 turn，也不发占位帧


# ------------------------------------------- F4b 直答 resume_question 语义
# （relay-question 范式对齐：qid 一次性凭证 + 墓碑重放防线 + 守卫/
# checkpoint 双信号拒绝；四分支——重放恰好一次 / 过期 qid / 无待答 /
# 已答再答——见 tests/api/test_relay_question.py 的同款幂等写法。）


def _arm_pending(ad, chat_key="zhang", sid="sess1", qid="q1",
                 options=("A", "B")):
    """武装一条待答登记 + 内存守卫（_spawn 由各测试自行 patch 捕获）。"""
    import ginno_runtime.server_shared as shared

    ad._pending_q[chat_key] = {"session_id": sid, "question_id": qid,
                               "options": list(options)}
    shared._PENDING_RESUME.add(sid)
    shared._PENDING_KIND[sid] = "user_question"


def _disarm(sid="sess1"):
    import ginno_runtime.server_shared as shared

    shared._PENDING_RESUME.discard(sid)
    shared._PENDING_KIND.pop(sid, None)


def _capture_resumes(monkeypatch):
    import ginno_runtime.api.stream.resume as resume_mod

    resumed: list[tuple[str, dict]] = []
    monkeypatch.setattr(resume_mod, "_spawn_resume_task",
                        lambda sid, val, cfg: resumed.append((sid, val)))
    return resumed


def _fake_turn_sink(monkeypatch, turns):
    """把 ensure_channel_session / run_channel_turn 换成最小捕获桩。"""
    import ginno_runtime.channels.wecom.adapter as adapter_mod

    async def fake_ensure(ginno_sid, *, default_agent_id=None, title=None,
                          channel=None):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    async def fake_run(session, text, tap, **kw):
        turns.append({"text": text, "tap": tap, **kw})

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "run_channel_turn", fake_run)


async def test_wecom_answer_replay_executes_once(tmp_path: Path, monkeypatch):
    """四分支①（重放恰好执行一次）：首答经 resume_question 恰一次（qid
    一次性凭证：先弹登记再恢复）；企微 at-least-once 重放同文本 → 命中
    渠道墓碑被消化 + 告知，不二次 resume、不开新 turn。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    _arm_pending(ad)
    resumed = _capture_resumes(monkeypatch)
    try:
        await ad.handle_msg(_msg_body("2"), _frame_of())
        assert len(resumed) == 1
        assert resumed[0][0] == "sess1"
        assert resumed[0][1]["option_index"] == 1
        assert resumed[0][1]["answer"] == "B"
        tb = ad._answered_q["zhang"]
        assert tb["qid"] == "q1" and tb["answer"] == "B"
        assert tb["answered_by"] == "wecom" and tb["raw"] == "2"
        # 重放同一回调文本：消化 + 告知，零二次执行
        await ad.handle_msg(_msg_body("2"), _frame_of())
        assert len(resumed) == 1
        assert ad.client.responds == []  # 无新 turn / 无占位帧
        assert any("未重复执行" in c for _, c in ad.client.pushes)
    finally:
        _disarm()


async def test_wecom_answer_expired_qid_rejected(tmp_path: Path, monkeypatch):
    """四分支②（过期 qid 拒绝）：登记还在、但守卫与 checkpointer 双信号
    都说「没在等」（超时已跳过 / turn 已死 / 重启丢守卫且无 parked 事实）
    → 拒绝 + 告知，不 resume、不开新 turn、登记即销。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    ad._pending_q["zhang"] = {"session_id": "sess-dead",
                              "question_id": "q-old", "options": ["A", "B"]}
    resumed = _capture_resumes(monkeypatch)
    # 守卫未武装；isolated_home 已清 _SESSIONS → arm 无从以 checkpoint 武装
    await ad.handle_msg(_msg_body("2"), _frame_of())
    assert resumed == []
    assert "zhang" not in ad._pending_q  # 一次性凭证：登记已销
    assert ad.client.responds == []       # 不回落成新 turn
    assert any("已结束" in c for _, c in ad.client.pushes)


async def test_wecom_answer_no_pending_dispatches_new_turn(
        tmp_path: Path, monkeypatch):
    """四分支③（无待答问题拒绝）：无登记无墓碑 → 不 resume，按普通消息
    开新 turn（既有路由行为保持，正常聊天不被误吞）。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    resumed = _capture_resumes(monkeypatch)
    turns: list[dict] = []
    _fake_turn_sink(monkeypatch, turns)
    await ad.handle_msg(_msg_body("帮我看下天气"), _frame_of())
    assert resumed == []
    assert turns and turns[0]["text"] == "帮我看下天气"
    assert ad.client.responds  # 正常 turn：占位首帧已发


async def test_wecom_answer_after_desktop_answer_rejected(
        tmp_path: Path, monkeypatch):
    """四分支④（已答再答拒绝）：桌面先答（resume_question 真跑，守卫即
    销 + relay 墓碑收口）→ 企微晚到回复（渠道登记未及清理的竞态窗口）
    被守卫/checkpoint 双信号拒绝：恰一次 resume、不开新 turn、只提示。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    _arm_pending(ad, sid="sess-raced", qid="q-raced")
    resumed = _capture_resumes(monkeypatch)
    try:
        from ginno_runtime.api.stream.resume import resume_question

        ok = await resume_question(
            "sess-raced", answer="A", option_index=0, answered_by="user")
        assert ok is True and len(resumed) == 1
        # 企微回复晚到（wecom tap 尚未收尾，登记还在）
        await ad.handle_msg(_msg_body("1"), _frame_of())
        assert len(resumed) == 1        # 恰一次，未二次执行
        assert ad.client.responds == []  # 未 dispatch
        assert "zhang" not in ad._pending_q
        assert any("已结束" in c for _, c in ad.client.pushes)
    finally:
        _disarm("sess-raced")


async def test_wecom_timeout_tombstone_late_reply_and_window(
        tmp_path: Path, monkeypatch):
    """超时墓碑的两面：窗口内晚到回复命中 wecom_timeout 墓碑 → 「已超时
    自动跳过」告知，不 resume、不开新 turn；窗口过期后墓碑惰性清理，
    消息照常回落 dispatch——TTL 只做内存卫生，正确性不依赖它。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    resumed = _capture_resumes(monkeypatch)
    ad.mark_question_answered(
        "zhang", qid="q-t", session_id="sess-t", skip=True, raw="2",
        answered_by="wecom_timeout")
    await ad.handle_msg(_msg_body("2"), _frame_of())
    assert resumed == []
    assert ad.client.responds == []
    assert any("已超时自动跳过" in c for _, c in ad.client.pushes)
    # 窗口过期：放行成新消息
    turns: list[dict] = []
    _fake_turn_sink(monkeypatch, turns)
    ad._answered_q["zhang"]["answered_at"] = time.time() - 3600
    ad.client.pushes.clear()
    await ad.handle_msg(_msg_body("2"), _frame_of())
    assert "zhang" not in ad._answered_q  # 惰性清理
    assert turns and turns[0]["text"] == "2"


def test_adapter_whitelist_and_channel_gate(tmp_path: Path):
    ad = _make_adapter(tmp_path, {"allowed_userids": ["li si"]})
    asyncio.run(ad.handle_msg(_msg_body(), _frame_of()))  # zhang 不在白名单
    assert ad.client.responds == []
    # 频道消息未被 @ → 忽略
    ad2 = _make_adapter(tmp_path, {})
    body = _msg_body("今天天气如何", chattype="group", chatid="wr1",
                     compat_info={"source": "channel"})
    asyncio.run(ad2.handle_msg(body, _frame_of()))
    assert ad2.client.responds == []


def test_adapter_enter_chat_welcome(tmp_path: Path):
    ad = _make_adapter(tmp_path, {"welcome_text": "你好呀"})
    frame = {"headers": {"req_id": "req9"}, "cmd": p.CMD_EVENT_CALLBACK}
    asyncio.run(ad.handle_event({"event": {"eventtype": "enter_chat"}}, frame))
    assert ad.client.responds and ad.client.responds[0][1]["text"]["content"] == "你好呀"


# ---------------------------------------------------------------- 语音转写


def _voice_body(content: str | None = "帮我订个明天十点的会") -> dict:
    """智能机器人协议的 voice 消息：只有企微服务端转写好的 content，
    没有音频文件（无 url/aeskey）。"""
    voice = {"content": content} if content is not None else {}
    return {"msgid": "v1", "msgtype": "voice", "chattype": "single",
            "from": {"userid": "zhang"}, "voice": voice}


def test_voice_dispatches_transcribed_content(tmp_path: Path, monkeypatch):
    """voice.content（企微服务端转写文本）直接驱动文本 turn。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    turns: list[dict] = []

    async def fake_ensure(ginno_sid, **kw):
        return ({"session_id": "sess1", "project_slug": "default",
                 "graph": None}, None)

    async def fake_run(session, text, tap, **kw):
        turns.append({"text": text, **kw})

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "run_channel_turn", fake_run)
    asyncio.run(ad.handle_msg(_voice_body(), _frame_of()))
    assert turns and turns[0]["text"] == "帮我订个明天十点的会"
    assert turns[0]["usage_source"] == "wecom_voice"


def test_voice_empty_content_hints(tmp_path: Path):
    """content 为空（静音/识别失败）→ 定格提示而不是开空 turn。"""
    ad = _make_adapter(tmp_path, {})
    asyncio.run(ad.handle_msg(_voice_body(""), _frame_of()))
    finishes = [b for _, b in ad.client.responds
                if b.get("stream", {}).get("finish")]
    assert finishes and "没有识别出内容" in finishes[0]["stream"]["content"]


async def test_adapter_busy_command_not_steered(tmp_path: Path, monkeypatch):
    """turn 在跑时发命令（/fork 等）：绝不 steer 注入模型，定格提示重发
    （2026-10-31 真机：/fork 被当 steering 文本吞掉，命令系统没机会跑）。"""
    pytest.importorskip("langchain_core")
    ad = _make_adapter(tmp_path, {})
    lock = asyncio.Lock()

    async def locked():
        async with lock:
            await asyncio.sleep(0.2)

    async def fake_ensure(ginno_sid, **kw):
        return ({"session_id": "sess1", "project_slug": "default"}, None)

    steered: list[str] = []

    def fake_steer(session, text):
        steered.append(text)
        return True

    import ginno_runtime.channels.wecom.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "ensure_channel_session", fake_ensure)
    monkeypatch.setattr(adapter_mod, "steer_channel_turn", fake_steer)
    holder = asyncio.create_task(locked())
    await asyncio.sleep(0.02)
    ad._session_locks["sess1"] = lock
    # 普通文本 → 照旧 steer
    await ad._run_text_turn("req2", "chat1",
                            {"session_id": "sess1", "project_slug": "default"},
                            "stream2", "帮我加查一下天气")
    assert steered == ["帮我加查一下天气"]
    # 命令 → 不 steer，回执提示
    await ad._run_text_turn("req3", "chat1",
                            {"session_id": "sess1", "project_slug": "default"},
                            "stream3", "/fork")
    assert len(steered) == 1  # /fork 没进 steer
    finishes = [b for _, b in ad.client.responds
                if b.get("stream", {}).get("finish")]
    assert any("未被注入" in b["stream"]["content"] for b in finishes)
    await holder


# ---------------------------------------------------------------- F7 产物上行（媒体回复）
# 协议依据 docs/wecom-media-protocol.md：image/file 只能走被动回复
# （aibot_respond_msg + 回调 req_id）；主动推送仅 markdown/card。


class _CannedUploadClient:
    """假 client：录制 request() 调用序，按 cmd 回 canned body（L1）。"""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def request(self, cmd, body=None, req_id=None, **kw):
        self.calls.append((cmd, dict(body or {})))
        if cmd == p.CMD_UPLOAD_MEDIA_INIT:
            return {"upload_id": "U1"}
        if cmd == p.CMD_UPLOAD_MEDIA_FINISH:
            return {"media_id": "M9"}
        return {}


async def test_upload_media_three_stage_sequence(tmp_path: Path):
    """upload+send 组合的 upload 半边：init → chunk×N → finish 调用序与
    body 字段（512KB+1 → 2 片，md5/total_chunks/base64 分片都对齐）。"""
    from ginno_runtime.channels.wecom.media import upload_media

    f = tmp_path / "report.pdf"
    payload = b"x" * (p.MEDIA_CHUNK_BYTES + 1)
    f.write_bytes(payload)
    cl = _CannedUploadClient()
    assert await upload_media(cl, f, media_type="file") == "M9"
    assert [c for c, _ in cl.calls] == [
        p.CMD_UPLOAD_MEDIA_INIT, p.CMD_UPLOAD_MEDIA_CHUNK,
        p.CMD_UPLOAD_MEDIA_CHUNK, p.CMD_UPLOAD_MEDIA_FINISH]
    init = cl.calls[0][1]
    assert init["type"] == "file" and init["filename"] == "report.pdf"
    assert init["total_size"] == len(payload) and init["total_chunks"] == 2
    assert init["md5"] == hashlib.md5(payload).hexdigest()
    c0, c1 = cl.calls[1][1], cl.calls[2][1]
    assert c0["upload_id"] == "U1" and c0["chunk_index"] == 0
    assert base64.b64decode(c0["base64_data"]) == payload[:p.MEDIA_CHUNK_BYTES]
    assert c1["chunk_index"] == 1 and c1["base64_data"]
    assert cl.calls[3][1] == {"upload_id": "U1"}


async def test_upload_media_rejects_size_limits(tmp_path: Path):
    """协议上限预检：image >10MB / file >20MB / <5B 均不发任何请求。"""
    from ginno_runtime.channels.wecom import media as media_mod

    img = tmp_path / "big.png"
    img.write_bytes(b"i" * (media_mod.MEDIA_TYPE_MAX_BYTES["image"] + 1))
    doc = tmp_path / "big.pdf"
    doc.write_bytes(b"d" * (media_mod.MEDIA_TYPE_MAX_BYTES["file"] + 1))
    tiny = tmp_path / "tiny.txt"
    tiny.write_bytes(b"abc")
    cl = _CannedUploadClient()
    for f, mt in ((img, "image"), (doc, "file"), (tiny, "file")):
        with pytest.raises(ValueError):
            await media_mod.upload_media(cl, f, media_type=mt)
    assert cl.calls == []  # 预检在 init 前拦下，省一次注定失败的三段式


def _mk_artifact(tmp_path: Path, fname: str, *, exists: bool = True) -> Path:
    """造一个产物文件；``exists=False`` 用于「文件不存在」负路径（名字须
    与同测试内其它产物不重复——tmp_path 是共享的）。"""
    f = tmp_path / fname
    if exists:
        f.write_bytes(b"payload-bytes")
    return f


async def test_tap_artifact_dispatch_matrix(tmp_path: Path, monkeypatch):
    """分流矩阵：png→image；webp→file（官方图片白名单仅 png/jpg/jpeg/gif）；
    pdf→file；未知扩展名与不存在的文件一律不上传不发送。"""
    from ginno_runtime.channels.wecom import media as media_mod

    uploads: list[tuple[Path, str]] = []

    async def fake_upload(client, path, *, media_type="file"):
        uploads.append((path, media_type))
        return f"MID-{media_type}"

    monkeypatch.setattr(media_mod, "upload_media", fake_upload)

    async def send(fname: str, *, exists: bool = True) -> FakeClient:
        ad = FakeAdapter()
        tap = WeComTap(ad, "req9", "chat1", "s1")
        f = _mk_artifact(tmp_path, fname, exists=exists)
        await tap.send_text(_frame("ref.emit", kind="file",
                                   name=f.name, ref_id=str(f)))
        return ad.client

    cl = await send("img1.png")
    assert uploads[-1][1] == "image"
    assert cl.sent_images == [("req9", "MID-image")] and cl.sent_files == []
    cl = await send("shot1.webp")
    assert uploads[-1][1] == "file"
    assert cl.sent_files == [("req9", "MID-file")] and cl.sent_images == []
    cl = await send("doc1.pdf")
    assert uploads[-1][1] == "file" and cl.sent_files[0][1] == "MID-file"
    n = len(uploads)
    await send("bad1.exe")              # 白名单外：未知类型不外发
    await send("miss1.png", exists=False)  # 文件不存在：静默跳过
    assert len(uploads) == n


async def test_tap_artifact_image_emit_uploads(tmp_path: Path, monkeypatch):
    """image.emit 触点（代码生成图片）：files.get_by_id 命中 → image 上行。"""
    from ginno_runtime.channels.wecom import media as media_mod

    img = tmp_path / "chart.png"
    img.write_bytes(b"\x89PNG fake")
    uploads: list[tuple[Path, str]] = []

    async def fake_upload(client, path, *, media_type="file"):
        uploads.append((path, media_type))
        return "m-img"

    monkeypatch.setattr(media_mod, "upload_media", fake_upload)

    import ginno_runtime.files as files_mod

    class _E:
        name = "chart.png"
        path = str(img)

    monkeypatch.setattr(files_mod, "get_by_id",
                        lambda fid: _E() if fid == "f1" else None)
    ad = FakeAdapter()
    tap = WeComTap(ad, "req9", "chat1", "s1")
    await tap.send_text(_frame("image.emit", file_id="f1", name="chart.png"))
    assert uploads and uploads[0][1] == "image"
    assert ad.client.sent_images == [("req9", "m-img")]
    # 未知 file_id → 静默
    await tap.send_text(_frame("image.emit", file_id="nope", name="x.png"))
    assert len(uploads) == 1


async def test_tap_artifact_upload_failure_falls_back_with_warning(
        tmp_path: Path, monkeypatch, caplog):
    """上传失败 → 降级 markdown 路径回执进流式回复 + warn 日志留痕。"""
    from ginno_runtime.channels.wecom import media as media_mod

    async def boom(client, path, *, media_type="file"):
        raise RuntimeError("upload exploded")

    monkeypatch.setattr(media_mod, "upload_media", boom)
    ad = FakeAdapter()
    tap = WeComTap(ad, "req9", "chat1", "s1")
    img = _mk_artifact(tmp_path, "failup.png")
    with caplog.at_level(logging.WARNING, logger="ginno.wecom"):
        await tap.send_text(_frame("ref.emit", kind="file",
                                   name=img.name, ref_id=str(img)))
    assert any("wecom_send_artifact_failed" in r.message for r in caplog.records)
    assert ad.client.sent_images == [] and ad.client.sent_files == []
    streams = [b for _, b in ad.client.responds if b.get("stream")]
    assert any("📎 产物文件（企业微信上传失败" in s["stream"]["content"]
               and str(img) in s["stream"]["content"] for s in streams)


async def test_tap_artifact_send_failure_falls_back_with_warning(
        tmp_path: Path, monkeypatch, caplog):
    """上传成功但发送失败 → 同一降级路径 + warn 日志。"""
    from ginno_runtime.channels.wecom import media as media_mod

    async def fake_upload(client, path, *, media_type="file"):
        return "m-ok"

    monkeypatch.setattr(media_mod, "upload_media", fake_upload)
    ad = FakeAdapter()
    ad.client.fail_media_send = True
    tap = WeComTap(ad, "req9", "chat1", "s1")
    doc = _mk_artifact(tmp_path, "failsend.pdf")
    with caplog.at_level(logging.WARNING, logger="ginno.wecom"):
        await tap.send_text(_frame("ref.emit", kind="file",
                                   name=doc.name, ref_id=str(doc)))
    assert any("wecom_send_artifact_failed" in r.message for r in caplog.records)
    assert ad.client.sent_files == []  # send_file 抛错，未记成功
    streams = [b for _, b in ad.client.responds if b.get("stream")]
    assert any("📎 产物文件" in s["stream"]["content"] for s in streams)


async def test_tap_push_only_artifact_skips_upload_and_pushes_receipt(
        tmp_path: Path, monkeypatch):
    """push_only tap（无回调 req_id）：aibot_send_msg 不支持媒体——不做
    注定失败的上传，直接路径回执走主动推送出口。"""
    from ginno_runtime.channels.wecom import media as media_mod

    async def must_not_upload(client, path, *, media_type="file"):
        raise AssertionError("push_only tap 不应触发上传")

    monkeypatch.setattr(media_mod, "upload_media", must_not_upload)
    ad = FakeAdapter()
    tap = WeComTap.push_only(ad, "chat1")
    img = _mk_artifact(tmp_path, "failup.png")
    await tap.send_text(_frame("ref.emit", kind="file",
                               name=img.name, ref_id=str(img)))
    await tap.close()
    # Exactly ONE push, to the tap's chat, carrying the path receipt with the
    # push_only note — and nothing through the callback/media outlets.
    assert len(ad.client.pushes) == 1
    chat, content = ad.client.pushes[0]
    assert chat == "chat1"
    assert "📎 产物文件" in content and str(img) in content
    assert "本轮无回复流" in content
    assert ad.client.responds == []
    assert ad.client.sent_images == [] and ad.client.sent_files == []


async def test_tap_finalize_flushes_text_media(tmp_path: Path, monkeypatch):
    """终稿正文里的本地媒体引用补发（2026-11-08 用户定向：markdown/attach_ref
    中发现图片/文件即触发发送——这里覆盖 markdown 文本路径）。

    c79b49cd 实案：agent 回复正文写有 8 张截图的绝对路径，企微侧只收到
    死文本。终稿后按 _send_artifact 全链路真发（image→send_image）；
    一路径一 turn 至多一次；非白名单扩展名不发。"""
    from ginno_runtime.channels.wecom import media as media_mod

    img = tmp_path / "shot1.png"
    img.write_bytes(b"\x89PNG fake")
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF fake")
    uploads: list[tuple[Path, str]] = []

    async def fake_upload(client, path, *, media_type="file"):
        uploads.append((path, media_type))
        return f"MID-{path.name}"

    monkeypatch.setattr(media_mod, "upload_media", fake_upload)

    ad = FakeAdapter()
    tap = WeComTap(ad, "reqM", "chatM", "sM")
    body = (f"已生成截图：`{img}`（见 {doc}）。markdown 语法同样命中："
            f"![shot]({img})。非白名单：/etc/hosts.eexe 不发。")
    await tap.send_text(_frame("token.delta", content=body))
    await tap.close()
    # image 与 file 各一次；同路径 markdown 重复引用不重发
    assert sorted((str(p), t) for p, t in uploads) == sorted([
        (str(img), "image"), (str(doc), "file")])
    assert ad.client.sent_images == [("reqM", "MID-shot1.png")]
    assert ad.client.sent_files == [("reqM", "MID-report.pdf")]
    # 幂等：重复 close 不再发
    await tap.close()
    assert len(ad.client.sent_images) == 1


async def test_tap_finalize_text_media_push_only_receipt(tmp_path: Path):
    """push_only tap（无 req_id）正文媒体 → 主动推送发不了媒体，走路径
    回执（_send_artifact 既有降级），不抛。"""
    img = tmp_path / "only.png"
    img.write_bytes(b"\x89PNG fake")
    ad = FakeAdapter()
    tap = WeComTap.push_only(ad, "chatP")
    await tap.send_text(_frame("token.delta", content=f"图在 {img}"))
    await tap.close()
    assert ad.client.sent_images == []
    assert ad.client.pushes and any(str(img) in c for _, c in ad.client.pushes)


def test_notify_turn_reply_media_hint(tmp_path: Path):
    """无 tap 收口补推的正文含媒体路径 → 主动通道发不了媒体，追加可达
    提示（文件名清单 + 桌面端/重发指引）。"""
    ad = _make_adapter(tmp_path, {})
    ad._mapper.bind(user_id="zhang", chat_id="czhang", ginno_session="sub1")
    img = "/tmp/shots/kernel-task.png"
    asyncio.run(ad.notify_turn_reply(
        "sub1", f"8 张截图已生成：{img} 等"))
    assert ad.client.pushes
    body = ad.client.pushes[-1][1]
    assert "📎 本轮附带 1 个文件" in body and "kernel-task.png" in body
    # 无媒体路径的正文不加提示
    asyncio.run(ad.notify_turn_reply("sub1", "纯文本结论"))
    assert "📎 本轮附带" not in ad.client.pushes[-1][1]
