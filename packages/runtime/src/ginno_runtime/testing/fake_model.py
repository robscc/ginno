"""A deterministic, scriptable fake chat model for tests and the ``GINNO_FAKE_LLM`` seam.

``ScriptedChatModel`` replays a fixed list of :class:`AIMessage` turns (plain text
or tool calls) instead of calling a real LLM. Driving the *real* compiled LangGraph
with it exercises the whole agent loop — tool execution, permission interrupts,
checkpointer persistence — with zero network and no API key.

Design notes (empirically validated against langchain-core 1.4.x + langgraph 1.2.x):

* Override the **internal** ``_generate`` (drives the node return value, the
  ``updates`` stream mode, and graph routing) and ``_astream`` (drives the
  ``messages`` stream mode the WebSocket layer turns into ``token.delta`` /
  ``tool.start`` events). ``bind_tools`` must be overridden too — the base class
  raises ``NotImplementedError`` and ``graph.agent_node`` calls it whenever the
  active agent allows any tool.
* To make the server emit ``tool.start``, the streamed tool call is split into a
  **name-first chunk with empty args** followed by an args chunk (see
  ``server._stream_graph``: it only fires ``tool.start`` when the chunk has a
  name, no index, and empty args).
* Structured-output tools (``render_widget`` / ``attach_ref``) and ``workflow_*``
  are surfaced by the server from the **complete** ``tool_calls`` on the AIMessage
  in ``updates`` mode — so put the full ``tool_calls`` on the ``_generate`` return
  value; the streaming chunk shape is irrelevant for them.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr

from ginno_runtime import jsonx as json


def script_tool_call(name: str, args: dict[str, Any] | None = None, call_id: str | None = None) -> dict:
    """Build a LangChain-style ``tool_call`` dict for use in :func:`script`."""
    return {
        "name": name,
        "args": args or {},
        "id": call_id or f"call_{uuid.uuid4().hex[:8]}",
        "type": "tool_call",
    }


def script(
    text: str | list[str | dict] = "",
    tool_calls: list[dict] | None = None,
    msg_id: str | None = None,
    usage: dict | None = None,
) -> AIMessage:
    """Build one scripted assistant turn — plain text and/or tool calls.

    ``usage`` attaches ``usage_metadata`` (provider token counters) so tests
    can exercise usage telemetry (plan D1/D2) end to end.
    """
    return AIMessage(
        content=text,
        tool_calls=tool_calls or [],
        id=msg_id or f"fake_{uuid.uuid4().hex[:8]}",
        **({"usage_metadata": usage} if usage else {}),
    )


class _ScriptedRaise:
    """Marker: when the scripted model reaches this turn it raises ``exc``.

    Test seam for retry/on_error/timeout policies (stability plan P2): pair
    with :func:`script` turns to simulate "fail once, then recover".
    """

    def __init__(self, exc: BaseException):
        self.exc = exc


def _request_mentions(messages: Any, needle: str) -> bool:
    """True when some HumanMessage of ``messages`` contains ``needle``."""
    return any(
        getattr(m, "type", "") == "human" and needle in _content_text(getattr(m, "content", ""))
        for m in (messages or [])
    )


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def script_raise(exc: BaseException) -> _ScriptedRaise:
    """Script a provider failure: the next model call raises ``exc``."""
    return _ScriptedRaise(exc)


class _ScriptedRouted:
    """Marker: a scripted turn that is consumed ONLY when ``needle`` appears in
    some HumanMessage of the request; otherwise the pointer skips past it.

    Lets ONE scripted model serve two interleaved callers deterministically
    (the main turn and a concurrent side question — ``tests/e2e/
    test_side_question_flow.py``): each side's turns are guarded by a needle
    only that side's requests contain, so call ORDER no longer decides which
    script entry a caller pops. Plain (unrouted) entries keep FIFO semantics.
    """

    def __init__(self, needle: str, msg: AIMessage):
        self.needle = needle
        self.msg = msg


def script_when(
    needle: str,
    text: str | list[str | dict] = "",
    tool_calls: list[dict] | None = None,
    usage: dict | None = None,
) -> _ScriptedRouted:
    """Build a routed scripted turn: consumed only by requests containing ``needle``."""
    return _ScriptedRouted(needle, script(text, tool_calls, usage=usage))


class ScriptedChatModel(BaseChatModel):
    """Replay a fixed list of AIMessage turns. Each call pops the next turn.

    Entries may also be :func:`script_raise` markers (stability plan P2): when
    popped, the model call raises instead of returning a message — the seam
    for retry/on_error/timeout tests."""

    scripts: list[Any] = []
    _i: int = PrivateAttr(default=0)
    _used: list = PrivateAttr(default_factory=list)  # routed 条目的消费标记

    @property
    def _llm_type(self) -> str:
        return "ginno-scripted-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        # The graph calls this whenever the agent allows a tool; the fake ignores
        # the toolset and just replays its script. Returning self keeps the script
        # pointer intact across the bind.
        return self

    def _next(self, messages: Any = None) -> AIMessage:
        # No scripts at all (e.g. GINNO_FAKE_LLM set without GINNO_FAKE_LLM_SCRIPTS):
        # run in "placeholder" mode and answer every turn with a self-explanatory
        # message that echoes the question and explains how to get a real answer,
        # so the demo never looks like a silent "OK" bug.
        if not self.scripts:
            return self._placeholder(messages)
        # Script exhausted mid-conversation: return a terminal tool-less message so
        # the graph always reaches END. Without this, a block/ask that routes back
        # to the agent (Command(goto="agent")) would re-offer the last tool and
        # loop forever (never hitting the recursion limit, so no error event would
        # fire and a WS test would hang).
        if self._i >= len(self.scripts):
            return AIMessage(content="")
        msg = self.scripts[self._i]
        if isinstance(msg, _ScriptedRouted):
            # 混排语义：plain 条目仍按 FIFO 指针消费（指针跳过 routed 条目）；
            # plain 用尽后按 needle 取「该 needle 最早一条未消费的」routed 条目，
            # 所以两个并发调用方各走各的队列，与调用顺序无关。
            n = len(self.scripts)
            used = self._used
            used.extend([False] * (n - len(used)))
            j = self._i
            while j < n and isinstance(self.scripts[j], _ScriptedRouted):
                j += 1
            if j < n:
                self._i = j + 1
                msg = self.scripts[j]
            else:
                hit = next(
                    (
                        k
                        for k in range(n)
                        if isinstance(self.scripts[k], _ScriptedRouted)
                        and not used[k]
                        and _request_mentions(messages, self.scripts[k].needle)
                    ),
                    None,
                )
                if hit is None:
                    return AIMessage(content="")
                used[hit] = True
                msg = self.scripts[hit].msg
        else:
            self._i += 1
        if isinstance(msg, _ScriptedRaise):  # script_raise() seam (P2 tests)
            raise msg.exc
        return msg

    @staticmethod
    def _placeholder(messages: Any) -> AIMessage:
        question = ""
        for m in reversed(messages or []):
            if getattr(m, "type", "") == "human":
                c = getattr(m, "content", "")
                question = c if isinstance(c, str) else str(c)
                break
        q = question.strip() or "（空）"
        # NOTE: the chat bubble renders markdown now, but keep this free of
        # ** / > / ` markers anyway so it reads cleanly as plain instructions.
        text = (
            "[ GINNO 测试 / 演示模型 ]\n\n"
            "当前运行时启用了环境变量 GINNO_FAKE_LLM，且没有通过 GINNO_FAKE_LLM_SCRIPTS "
            "提供预设回复，所以这条回复由“占位模型”生成，并没有调用任何真实大模型。\n\n"
            f"你的问题：{q}\n\n"
            "想要真实回答，请：\n"
            "1) 在「设置 → 模型 API」里启用并“验证”通过一个模型提供商；\n"
            "2) 重启运行时，并去掉 GINNO_FAKE_LLM 这个环境变量。\n\n"
            "（如果只想让这个演示模型回复别的内容，可把 GINNO_FAKE_LLM_SCRIPTS 指向一个 JSON 回复列表。）"
        )
        # 兜底占位回复也带 usage_metadata（2026-11-16）：usage 遥测/ContextRing
        # 圆环（context_state ← latest_record）此前在 fake 环境全空——packaged
        # UI e2e（圆环阈值文案）因此拿不到 context。粗估 4 chars/token，够显示。
        input_tok = sum(len(str(getattr(m, "content", ""))) // 4 for m in messages) or 8
        return AIMessage(
            content=text,
            usage_metadata={
                "input_tokens": input_tok,
                "output_tokens": max(1, len(text) // 4),
                "total_tokens": input_tok + max(1, len(text) // 4),
            },
        )

    @staticmethod
    def _record_requests(messages: Any) -> None:
        """Test seam: GINNO_FAKE_LLM_LOG=<file> appends one JSON line per model
        request with every message's type and text. Lets a subprocess-based test
        assert WHAT THE MODEL WAS SHOWN (e.g. that imported history reached the
        request), which the scripted reply alone cannot prove — side calls such
        as title generation consume replies too. Best-effort: never raises."""
        path = os.environ.get("GINNO_FAKE_LLM_LOG")
        if not path:
            return
        try:
            row = {"pid": os.getpid(), "messages": [
                {"type": getattr(m, "type", ""), "content": _content_text(getattr(m, "content", ""))[:2000]}
                for m in (messages or [])
            ]}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self._record_requests(messages)
        # Test seam: GINNO_FAKE_LLM_DELAY=<seconds> sleeps per turn so a step
        # can be observed MID-execution (long model call) instead of finishing
        # in milliseconds. Sync path only — the async path sleeps without
        # blocking the loop (see _agenerate).
        delay = os.environ.get("GINNO_FAKE_LLM_DELAY")
        if delay:
            try:
                time.sleep(max(0.0, float(delay)))
            except ValueError:
                pass
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    async def _agenerate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        delay = os.environ.get("GINNO_FAKE_LLM_DELAY")
        if delay:
            try:
                await asyncio.sleep(max(0.0, float(delay)))
            except ValueError:
                pass
        return self._generate(messages, stop, run_manager, **kwargs)

    def _stream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any):
        yield from self._iter_chunks(self._next(messages))

    async def _astream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
        self._record_requests(messages)
        for chunk in self._iter_chunks(self._next(messages)):
            yield chunk

    @staticmethod
    def _iter_chunks(msg: AIMessage):
        """Yield ChatGenerationChunks for the messages stream mode.

        The LAST chunk carries the scripted message's ``usage_metadata`` (when
        set), mirroring real providers that report usage on the final chunk —
        this drives the server's usage telemetry (plan D1/D2) in tests.
        """
        cid = msg.id or f"fake_{uuid.uuid4().hex[:8]}"
        usage = getattr(msg, "usage_metadata", None)
        if msg.tool_calls:
            if msg.content:
                yield ChatGenerationChunk(message=AIMessageChunk(content=msg.content, id=cid))
            last = len(msg.tool_calls) - 1
            for i, tc in enumerate(msg.tool_calls):
                # 1) name-first chunk with empty args → fires server "tool.start"
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        id=cid,
                        tool_call_chunks=[
                            {"name": tc["name"], "id": tc.get("id"), "args": "", "index": i}
                        ],
                    )
                )
                # 2) args chunk (final one carries usage)
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        id=cid,
                        tool_call_chunks=[
                            {"name": None, "id": None, "args": json.dumps(tc.get("args") or {}), "index": i}
                        ],
                        **({"usage_metadata": usage} if i == last and usage else {}),
                    )
                )
        else:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=msg.content,
                    id=cid,
                    **({"usage_metadata": usage} if usage else {}),
                )
            )


def _scripts_from_env() -> list[AIMessage]:
    """Parse ``GINNO_FAKE_LLM_SCRIPTS`` into a turn list.

    Accepts either a path to a JSON file or an inline JSON string. The JSON is a
    list of turns: ``[{"content": "...", "tool_calls": [{"name", "args"}]}, ...]``.
    Returns an **empty** list when unset/invalid — in that case ScriptedChatModel
    runs in placeholder mode (see ``_placeholder``) instead of replying a bare
    canned string.
    """
    raw = os.environ.get("GINNO_FAKE_LLM_SCRIPTS", "")
    if not raw:
        return []
    try:
        if os.path.exists(raw):
            with open(raw, encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = json.loads(raw)
    except (json.JSONDecodeError, OSError):
        return []

    turns: list[AIMessage] = []
    for item in data if isinstance(data, list) else [data]:
        calls = [
            script_tool_call(tc.get("name", ""), tc.get("args") or {})
            for tc in (item.get("tool_calls") or [])
        ]
        msg = script(
            text=item.get("content", ""),
            tool_calls=calls,
            usage=item.get("usage"),  # optional per-turn token counters
        )
        # Optional router: consumed only by requests whose user text contains
        # ``when`` (see _ScriptedRouted) — lets one script serve a main turn and
        # a concurrent side question deterministically, independent of call order.
        when = item.get("when")
        turns.append(_ScriptedRouted(str(when), msg) if when else msg)
    return turns


def build_fake_model() -> ScriptedChatModel:
    """Construct a :class:`ScriptedChatModel` from ``GINNO_FAKE_LLM_SCRIPTS``.

    Used by the ``GINNO_FAKE_LLM`` seam in :func:`ginno_runtime.models.build_model`
    so a subprocess-launched server (e.g. a full-process e2e) is deterministic
    without a real provider.
    """
    return ScriptedChatModel(scripts=_scripts_from_env())
