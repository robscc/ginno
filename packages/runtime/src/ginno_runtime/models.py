"""Model factory — build a LangChain chat model from a provider id.

Reads provider config from settings.json `providers` (see providers.py).
Sampling params: temperature + max_tokens as explicit top-level kwargs —
langchain warns ("should be specified explicitly") whenever max_tokens rides
inside model_kwargs. base_url + api_key as top-level kwargs (verified present
on ChatAnthropic + ChatOpenAI).
"""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

from . import providers as prov_mod
from ._version import ginno_user_agent
from .model_tags import LEGACY_EFFORTS, codex_efforts, codex_tag, model_capabilities, resolve_model_effort
from .service_tier import model_service_tiers

# Per-request timeout (seconds) for chat calls. Without this the SDK falls back
# to its ~600s default and a stalled gateway makes a turn hang for minutes (the
# 7m49s "stuck at 'now creating doc'" symptom). A finite value fails fast on a
# network stall while still allowing a long, steadily-streaming answer. NOTE:
# ChatAnthropic's pydantic config only accepts a *number* here (not an
# httpx.Timeout object), so we pass seconds. The *generator-level* stall (model
# stuck mid-generation, not a network read) is handled separately by the
# per-chunk stall watchdog in server._stream_graph (CHUNK_TIMEOUT_S).
# Module-level so tests can monkeypatch a short value. P2 contract 7: this is
# now the FALLBACK — the provider config's ``timeout_s`` (default 300, merged
# by normalize_config) overrides it per provider, so long replies are bounded
# by the value the settings UI actually shows.
CHAT_TIMEOUT_S = 180.0


def _chat_timeout(cfg: dict[str, Any] | None = None) -> float:
    """Per-request timeout: the provider config's ``timeout_s`` when set (P2
    contract 7), else the module default. A malformed stored value degrades to
    the default instead of poisoning model construction."""
    try:
        t = float((cfg or {}).get("timeout_s") or 0)
    except (TypeError, ValueError):
        t = 0.0
    return t if t > 0 else CHAT_TIMEOUT_S


# Lazily-built (import-time work stays off the startup path like the rest of
# this module) and cached: one ChatOpenAI subclass shared by every build.
_REASONING_CLS: type | None = None


def _reasoning_chat_openai() -> type:
    """ChatOpenAI subclass that preserves third-party ``reasoning_content``.

    langchain-openai 1.x targets the official OpenAI spec only and silently
    drops non-standard streaming delta fields — notably ``reasoning_content``,
    which Qwen/DashScope compatible-mode, DeepSeek and vLLM gateways use for
    thinking-mode output. Ginno's UI pipeline reads that field from
    ``additional_kwargs`` (api/stream.py → ``thinking.delta`` event;
    api/messages_ui.py replays it into history), so re-attach it after the
    base conversion. Chunk accumulation (AIMessageChunk + AIMessageChunk)
    merges additional_kwargs, so the persisted message carries the full
    reasoning text — same shape the 0.3.x era produced.
    """
    global _REASONING_CLS
    if _REASONING_CLS is not None:
        return _REASONING_CLS

    from langchain_openai import ChatOpenAI

    class ReasoningChatOpenAI(ChatOpenAI):
        # Emit ``reasoning_content`` on the way back out (see
        # _replay_reasoning_content). Default on for openai-compatible
        # gateways, off for the official OpenAI endpoint — build_model decides
        # from the protocol; ``reasoning_passthrough`` in the provider config
        # overrides either way.
        reasoning_passthrough: bool = True
        history_origin: str = ""
        ginno_context_window: int = 0
        service_tier_provider: str = ""

        def _history_origin(self, kwargs: dict) -> str:
            if not self.history_origin:
                return ""
            endpoint = "responses" if self._use_responses_api({**self.model_kwargs, **kwargs}) else "chat"
            return f"{self.history_origin}:{endpoint}"

        def _convert_chunk_to_generation_chunk(
            self, chunk, default_chunk_class, base_generation_info
        ):
            gen_chunk = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            if gen_chunk is None:
                return None
            try:
                choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
                delta = (choices[0].get("delta") or {}) if choices else {}
            except (AttributeError, IndexError, TypeError):
                delta = {}
            rc = delta.get("reasoning_content")
            # Membership, not truthiness: DeepSeek returns
            # ``reasoning_content: ""`` on some tool-call turns and then
            # requires that exact field back on the next request.
            if rc is not None:
                ak = getattr(gen_chunk.message, "additional_kwargs", None)
                if ak is not None:
                    ak["reasoning_content"] = rc
            return gen_chunk

        def _get_request_payload(
            self, input_, *, stop: list[str] | None = None, **kwargs: Any
        ) -> dict:
            from .model_history import request_history

            persistent = kwargs.pop("ginno_persistent_session", None)
            origin = self._history_origin(kwargs)
            messages = request_history(self._convert_input(input_).to_messages(), origin)
            if origin and (response_id := kwargs.get("previous_response_id")):
                if not any(message.response_metadata.get("id") == response_id for message in messages):
                    kwargs.pop("previous_response_id")
            messages = _with_interrupted_tool_results(messages)
            if persistent:
                from .reasoning_mode import continuation, persistent_payload

                messages, previous = continuation(messages, persistent)
            payload = super()._get_request_payload(messages, stop=stop, **kwargs)
            if persistent:
                persistent_payload(payload, previous)
            if self.reasoning_passthrough:
                _replay_reasoning_content(messages, payload)
            return payload

        def _stream_responses(self, messages, stop=None, run_manager=None, **kwargs):
            request_id = uuid4().hex
            for gen in super()._stream_responses(
                messages, stop=stop, run_manager=run_manager, **kwargs
            ):
                yield bridge_responses_reasoning(gen, request_id, keep_text=self.use_responses_api is True)

        async def _astream_responses(self, messages, stop=None, run_manager=None, **kwargs):
            request_id = uuid4().hex
            async for gen in super()._astream_responses(
                messages, stop=stop, run_manager=run_manager, **kwargs
            ):
                yield bridge_responses_reasoning(gen, request_id, keep_text=self.use_responses_api is True)

    _REASONING_CLS = ReasoningChatOpenAI
    return _REASONING_CLS


def _with_interrupted_tool_results(messages: list[Any]) -> list[Any]:
    """Make every assistant ``tool_calls`` batch answerable for the provider.

    Two shapes break the OpenAI/Anthropic contract, and both have been seen in
    live sessions:

    * a ``tool_calls`` message with no answers at all — a turn killed between
      its assistant step committing and the tools node running (app quit /
      sidecar rebuild), or a hook block that appended a synthetic assistant
      message instead of a tool result;
    * a tool result that does NOT immediately follow its assistant because two
      assistant tool-call messages were committed back to back
      (``[AI(X), AI(Y), Tool(X)]``, 2026-10-23 session 4e5b9f89). The real
      response then lands after the wrong assistant and the provider reports
      the call as unanswered.

    Repair, on the payload copy only (persisted history is untouched):

    * answers are re-attached directly after their assistant, in call order —
      a healthy history is a no-op;
    * missing answers get the same ``(interrupted)`` placeholders the stop
      heal uses;
    * a ``ToolMessage`` whose call no longer exists anywhere in its turn is
      dropped — a provider rejects it as "not a response to a tool call".

    Segments are split on user/system messages; tool results never cross one,
    so the repair can never move an answer into a different turn.
    """
    from langchain_core.messages import (
        AIMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )

    out: list[Any] = []

    def _call_ids(m: Any) -> list[tuple[str, str]]:
        ids: list[tuple[str, str]] = []
        for attr in ("tool_calls", "invalid_tool_calls"):
            for tc in getattr(m, attr, None) or []:
                if isinstance(tc, dict) and tc.get("id"):
                    ids.append((str(tc["id"]), str(tc.get("name") or "")))
        return ids

    def _flush_segment(segment: list[Any]) -> None:
        by_id: dict[str, Any] = {}
        for m in segment:
            if isinstance(m, ToolMessage):
                tid = str(getattr(m, "tool_call_id", None) or "")
                if tid and tid not in by_id:
                    by_id[tid] = m
        claimed: set[str] = set()
        for m in segment:
            if isinstance(m, ToolMessage):
                continue  # re-emitted next to its call, or dropped as orphan
            out.append(m)
            if not isinstance(m, AIMessage):
                continue
            for tid, name in _call_ids(m):
                if tid in claimed:
                    continue
                claimed.add(tid)
                answer = by_id.get(tid)
                if answer is not None:
                    out.append(answer)
                else:
                    out.append(
                        ToolMessage(
                            content="(interrupted)",
                            tool_call_id=tid,
                            name=name or None,
                        )
                    )

    segment: list[Any] = []
    for m in messages:
        if isinstance(m, (HumanMessage, SystemMessage)):
            if segment:
                _flush_segment(segment)
                segment = []
            out.append(m)
        else:
            segment.append(m)
    if segment:
        _flush_segment(segment)
    return out


def _reasoning_text(message: Any) -> str | None:
    """Best-effort ``reasoning_content`` for one assistant message.

    Two shapes reach us:

    * third-party gateways (DeepSeek / Qwen / vLLM) stream it as a delta field,
      which ReasoningChatOpenAI parks in ``additional_kwargs``;
    * Same-source compatible gateways can also emit structured thinking blocks.
      The request history filter handles ownership before this translation.
    """
    ak = getattr(message, "additional_kwargs", None) or {}
    if "reasoning_content" in ak:
        rc = ak.get("reasoning_content")
        if isinstance(rc, str):
            return rc
        if isinstance(rc, list):
            parts = [
                str(b.get("text") or "")
                for b in rc
                if isinstance(b, dict)
            ]
            if parts:
                return "".join(parts)
    content = getattr(message, "content", None)
    if isinstance(content, list):
        parts = [
            str(b.get("thinking") or b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") in ("thinking", "reasoning")
        ]
        if parts:
            return "".join(parts)
    return None


def _replay_reasoning_content(messages: list[Any], payload: dict) -> None:
    """Put ``reasoning_content`` back on the assistant messages of a request.

    langchain-openai's ``_convert_message_to_dict`` sends only the official
    OpenAI message shape, so reasoning never round-trips and DeepSeek's
    thinking mode answers 400 ("The `reasoning_content` in the thinking mode
    must be passed back to the API"). Verified against the live API
    (2026-10-23): **every** assistant message that carries ``tool_calls`` must
    replay it, and so must the final assistant message of the request even
    when it has no tool calls (a synthetic tail — a hook-blocked result, an
    injected notice — otherwise 400s). Mid-history content-only turns were
    tolerated, but the documented contract asks for all of them, and an empty
    string is accepted; filling every assistant message keeps the rule simple
    and covers both shapes.

    The wire list is 1:1 with ``messages`` on the chat-completions path; any
    other shape (Responses API, pre-converted input) is left untouched.
    """
    wire = payload.get("messages")
    if not isinstance(wire, list) or len(wire) != len(messages):
        return
    for message, msg_dict in zip(messages, wire):
        if not isinstance(msg_dict, dict) or msg_dict.get("role") != "assistant":
            continue
        rc = _reasoning_text(message)
        if rc is None:
            # Nothing to replay (a turn from a non-thinking provider, or a
            # synthetic assistant message). The field must still be present;
            # DeepSeek accepts an empty string.
            rc = ""
        msg_dict["reasoning_content"] = rc


# Lazily-built Responses-API class shared by every build (same pattern as
# ReasoningChatOpenAI above).
_RESPONSES_CLS: type | None = None


def responses_request_id(message: Any, *, fallback_id: str = "") -> str:
    """Use the SDK request marker, or the LangChain message ID in older history."""
    kwargs = getattr(message, "additional_kwargs", None) or {}
    request = (kwargs.get("ginno_response_request") or {}).get("id")
    return request or getattr(message, "id", None) or fallback_id


def responses_reasoning_parts(message: Any, *, request_id: str) -> list[dict[str, str]]:
    """Project only visible Responses summaries, preserving item and part boundaries."""
    def parts_of(block: dict, item: int) -> list[dict[str, str]]:
        summary = block.get("summary")
        if not isinstance(summary, list):
            return []
        # LangChain's Responses converter preserves the output item index on
        # deltas (even when it omits item_id) and summary_index on each part.
        item_key = block.get("index", block.get("id") or item)
        return [
            {"id": f"{request_id}/{item_key}/{part.get('index', i)}", "text": part["text"]}
            for i, part in enumerate(summary)
            if isinstance(part, dict)
            and part.get("type") == "summary_text"
            and isinstance(part.get("text"), str)
            and part["text"]
        ]

    content = getattr(message, "content", None)
    if isinstance(content, list):
        parts = [
            part for i, block in enumerate(content)
            if isinstance(block, dict) and block.get("type") == "reasoning"
            for part in parts_of(block, i)
        ]
        if parts:
            return parts
    legacy = (getattr(message, "additional_kwargs", None) or {}).get("reasoning")
    if isinstance(legacy, dict) and legacy.get("type", "reasoning") == "reasoning":
        return parts_of(legacy, 0)
    return []


def bridge_responses_reasoning(gen_chunk, request_id: str = "", *, keep_text: bool = True):
    """Keep the request identity stable through LangChain chunk merging and history."""
    message = getattr(gen_chunk, "message", None)
    kwargs = getattr(message, "additional_kwargs", None)
    if kwargs is None:
        return gen_chunk
    if request_id:
        # Keep the same identity on reasoning, text and tool chunks. LangChain
        # preserves identical nested IDs when merging the checkpoint message.
        kwargs["ginno_response_request"] = {"id": request_id}
    if keep_text and (parts := responses_reasoning_parts(message, request_id=request_id)):
        kwargs["reasoning_content"] = "".join(part["text"] for part in parts)
    return gen_chunk


def _responses_chat_openai() -> type:
    """Pin the Responses route while sharing the OpenAI streaming adapter."""
    global _RESPONSES_CLS
    if _RESPONSES_CLS is None:
        class ResponsesReasoningChatOpenAI(_reasoning_chat_openai()):
            reasoning_passthrough: bool = False
            image_generation_model: str = ""

            async def _astream(self, *args, **kwargs):
                # ChatOpenAI._astream invokes its parent's _astream_responses
                # directly. Wrap the per-call copy before that dispatch.
                instance = self
                if kwargs.get("ginno_persistent_session"):
                    from types import SimpleNamespace

                    from .reasoning_mode import CheckedResponses

                    if self.include_response_headers or self._uses_gateway:
                        raise ValueError("当前网关的原始响应模式无法校验持续推理截止时间。")
                    client = SimpleNamespace(responses=CheckedResponses(self.root_async_client.responses))
                    instance = self.model_copy(update={"root_async_client": client})
                async for chunk in super(ResponsesReasoningChatOpenAI, instance)._astream(*args, **kwargs):
                    yield chunk

        _RESPONSES_CLS = ResponsesReasoningChatOpenAI
    return _RESPONSES_CLS


def _glm_anthropic_payload(payload: dict) -> dict:
    """Use portable Anthropic messages for GLM-5.3 and its gateway aliases."""
    model = str(payload.get("model") or "").rsplit("/", 1)[-1].lower()
    if model != "glm-5.3" and not model.startswith("glm-5.3-"):
        return payload

    def clean_blocks(blocks: Any) -> Any:
        if not isinstance(blocks, list):
            return blocks
        cleaned = []
        for block in blocks:
            if not isinstance(block, dict):
                cleaned.append(block)
                continue
            kind = block.get("type")
            if kind in ("thinking", "redacted_thinking"):
                continue
            item = {key: value for key, value in block.items() if key != "cache_control"}
            if kind == "tool_result" and "content" in item:
                item["content"] = clean_blocks(item["content"])
            cleaned.append(item)
        return cleaned

    cleaned = {key: value for key, value in payload.items() if key != "cache_control"}
    messages = []
    for message in payload["messages"]:
        content = clean_blocks(message["content"])
        if content == [] and message["content"] and message["role"] == "assistant":
            continue
        messages.append({**message, "content": content})
    cleaned["messages"] = messages
    for key in ("system", "tools"):
        if key in cleaned:
            cleaned[key] = clean_blocks(cleaned[key])
    return cleaned


# Lazily-built Anthropic class (same pattern as ReasoningChatOpenAI): the
# provider needs the same dangling-tool_call repair as the OpenAI path.
_ANTHROPIC_CLS: type | None = None


def _healing_chat_anthropic() -> type:
    global _ANTHROPIC_CLS
    if _ANTHROPIC_CLS is not None:
        return _ANTHROPIC_CLS

    from langchain_anthropic import ChatAnthropic

    class HealingChatAnthropic(ChatAnthropic):
        history_origin: str = ""
        ginno_context_window: int = 0

        def _history_origin(self, kwargs: dict) -> str:
            return self.history_origin

        def _get_request_payload(
            self, input_, *, stop: list[str] | None = None, **kwargs: Any
        ) -> dict:
            from .model_history import request_history

            messages = request_history(self._convert_input(input_).to_messages(), self.history_origin)
            messages = _with_interrupted_tool_results(messages)
            payload = super()._get_request_payload(messages, stop=stop, **kwargs)
            return _glm_anthropic_payload(payload)

    _ANTHROPIC_CLS = HealingChatAnthropic
    return _ANTHROPIC_CLS


# ---- 思考强度(thinking-effort-design.md §1/§3)-----------------------------
THINKING_EFFORTS = LEGACY_EFFORTS


# 档位 → token 预算内置默认;provider 配置 thinking_budgets 可整体覆盖。
_THINKING_BUDGETS = {"low": 4096, "medium": 16384, "high": 32768}


def normalize_effort(value: Any) -> str | None:
    """容错解析档位:None/"auto"/空/非法值 → None(= 跟随 provider 配置)。"""
    v = str(value or "").strip().lower()
    return v if v in THINKING_EFFORTS else None


def thinking_budgets(cfg: dict) -> dict[str, int]:
    """档位 → token 预算;provider 配置 thinking_budgets 的正整数覆盖默认。"""
    out = dict(_THINKING_BUDGETS)
    custom = cfg.get("thinking_budgets")
    if isinstance(custom, dict):
        for k in out:
            try:
                n = int(custom.get(k) or 0)
            except (TypeError, ValueError):
                continue
            if n > 0:
                out[k] = n
    return out


def thinking_dialect(cfg: dict, model: str | None) -> str:
    """openai-compat 的思考方言:qwen / zhipu / glm / deepseek / generic
    (按模型名 + base_url 判别;判别不出 → generic 尽力透传 reasoning_effort)。

    路由前缀（2026-11-22 会话 1821ce8 报障实案）：magpie 等网关用
    ``pool/model`` 名（zhipu/glm-5.3、bailian-token-plan-2/qwen3.8-max），
    整串 startswith 会被池名遮蔽误判 generic——取 ``/`` 末段（leaf）判别，
    全名仅作补充命中。zhipu 判定优先于 glm：zhipu 池的 leaf 也是 glm 开头，
    但上游（Zhipu 官方兼容层）吃 reasoning_effort 且值域特有
    （none/minimal/low/medium/high/xhigh/max，1210 报错实证）——旧 thinking
    开关在它那儿只减不关（disabled 实测仍回 19 字思考）。
    """
    m = (model or "").lower()
    # leaf 优先于全名：qwen-token-plan/glm-5.3 的模型是 glm，全名 startswith
    # ("qwen") 会误判（实测踩坑）——只有 leaf 判不出时才看全名。
    leaf = m.rsplit("/", 1)[-1] if "/" in m else m
    base = str(cfg.get("base_url") or "").lower()
    if leaf.startswith(("qwen", "qwq")):
        return "qwen"
    if "dashscope" in base:
        return "qwen"
    if m.startswith("zhipu/") or "zhipu" in base:
        # 仅网关 zhipu 池（模型名 zhipu/ 前缀或 base_url 含 zhipu）——
        # bigmodel 直连端点仍走 glm 老开关（GLM-4.x 系原生参数，存量
        # 契约）；GLM-5 系新值域 reasoning_effort 只在 zhipu 池实测过。
        return "zhipu"
    if leaf.startswith(("glm", "chatglm")) or "bigmodel" in base:
        return "glm"
    if "deepseek" in leaf:
        return "deepseek"
    return "generic"


def _effective_effort(cfg: dict, model: str | None, value: Any) -> str | None:
    """The per-model tag takes precedence over the provider-wide default."""
    if cfg.get("thinking_mode") == "none" and codex_tag(cfg, model) is None:
        return None
    return resolve_model_effort(cfg, model, value)


def _sampling(cfg: dict[str, Any]) -> tuple[float | None, int | None]:
    """Sampling params for the chat constructors (both explicit kwargs).

    max_tokens 语义(2026-10-16,office-bench 根因修复):正值 → int 值;
    0 → None(完全不传,交由端点自决——thinking 模型的 reasoning 计入输出
    预算,一个过小的上限会让重任务在思考阶段耗尽预算、content 一个字不吐);
    缺省(None,只有未 normalize 的调用方)→ 沿用历史默认 8192。
    以显式 ``max_tokens=`` kwarg 传给 ChatX 构造器,不再经 model_kwargs
    (langchain 对后者每次打 UserWarning: should be specified explicitly)。
    """
    temperature = cfg.get("temperature")
    mt = cfg.get("max_tokens")
    max_tokens: int | None
    if mt is None:
        max_tokens = 8192
    elif int(mt) > 0:
        max_tokens = int(mt)
    else:  # 0 → None = 不传,端点自决
        max_tokens = None
    return (float(temperature) if temperature is not None else None, max_tokens)


def server_web_search_on(cfg: dict) -> bool:
    """True when this provider searches the web *itself*, through the
    Anthropic protocol's server-side ``web_search`` tool.

    Gin's own ``web_search`` tool (tools/web_tools.py) scrapes a search engine
    from the machine; that is unreachable on networks that block the public
    engines, and duplicating it makes the model search twice. Gateways that
    implement Anthropic's server tools (corporate model hubs, proxies) run the
    search on their side and return the results inline with the answer, so we
    bind their tool instead and leave ours unbound — see
    graph.build_all_tools.
    """
    return bool(cfg.get("protocol") == "anthropic" and cfg.get("server_web_search"))


# The server-side tool dict, passed through to the API verbatim. langchain-anthropic
# recognises any tool type starting with `web_search_` as builtin (its
# _BUILTIN_TOOL_PREFIXES) and forwards it without conversion, and web_search is GA
# so it needs no beta header. `max_uses` bounds gateway-side search calls per turn.
_SERVER_WEB_SEARCH_TYPE = "web_search_20250305"


def _server_web_search_tool(cfg: dict) -> dict[str, Any]:
    try:
        max_uses = int(cfg.get("server_web_search_max_uses") or 5)
    except (TypeError, ValueError):
        max_uses = 5
    return {
        "type": _SERVER_WEB_SEARCH_TYPE,
        "name": "web_search",
        "max_uses": max(1, min(max_uses, 20)),
    }


def _anthropic_with_server_search(model, cfg: dict):
    """Return *model* with every ``bind_tools`` call carrying the gateway's
    server-side web_search tool.

    The graph binds the per-agent tool allowlist itself
    (graph.agent_node_factory → model.bind_tools(allowed)), so pre-binding here
    would hand back a RunnableBinding with no bind_tools and the allowlist
    would be dropped. Subclassing keeps the normal bind path intact and makes
    the server tool unconditional — it is a model capability, not a tool the
    agent's allowlist can (or should) revoke.
    """
    base = type(model)

    class _WithServerWebSearch(base):
        def bind_tools(self, tools=None, **kwargs):
            merged = list(tools or [])
            if not any(
                isinstance(t, dict)
                and str(t.get("type") or "").startswith("web_search_")
                for t in merged
            ):
                merged.append(_server_web_search_tool(cfg))
            return super().bind_tools(merged, **kwargs)

    # Rebuild the same model as the subclass so pydantic validation still runs
    # (a plain __class__ assignment is rejected by pydantic's __setattr__).
    return _WithServerWebSearch(**cfg_dump_fields(model))


def cfg_dump_fields(model) -> dict[str, Any]:
    """The constructor fields of a pydantic model instance (best effort)."""
    try:
        return {k: getattr(model, k) for k in type(model).model_fields}
    except Exception:
        return {}


def resolve_api_key(raw: Any) -> str:
    """解析 api_key：支持 ``env:VAR`` 引用，让密钥不必落进可读的 settings.json。

    动机（2026-11-16 安全终验）：headless node 以非 root 用户跑，而入站 bash
    不受 exec_root 约束（见 guard 的 shell 判定），于是同用户可读的
    settings.json 里的明文 api_key 可被远端派活读走外传。
    支持 ``env:VAR`` 后，密钥可放进 root-only 的 systemd EnvironmentFile，
    settings.json 里只留一个无秘密的引用名。

    规则：
      · ``env:NAME`` → 取 os.environ[NAME]；缺失/空 → 抛 ValueError（fail-loud，
        绝不静默当无 key 继续，否则会以匿名请求打网关并产生难懂的 401）
      · 其它值原样返回（含空串，由调用方按各协议既有逻辑处理）
    **只在构建模型时解析**，不在配置读取层——否则 settings GET 会把明文
    回给前端，等于换个地方泄露。
    """
    val = str(raw or "")
    if not val.startswith("env:"):
        return val
    var = val[len("env:"):].strip()
    if not var:
        raise ValueError("api_key 写成 'env:' 但缺少变量名")
    got = os.environ.get(var, "")
    if not got:
        raise ValueError(
            f"api_key 引用环境变量 {var}，但该变量未设置或为空——"
            f"请在服务环境（如 systemd EnvironmentFile）中提供它"
        )
    return got


def _configure_codex_anthropic(
    kwargs: dict, cfg: dict, model: str | None, tag: dict, effort: str | None,
) -> None:
    saved = cfg.get("extra_body")
    saved = dict(saved) if isinstance(saved, dict) else {}
    nested = saved.pop("extra_body", None)
    extra = {**saved, **(nested if isinstance(nested, dict) else {})}
    output_config = extra.pop("output_config", None)
    output_config = dict(output_config) if isinstance(output_config, dict) else {}
    # An explicit conversation choice supersedes saved effort. Auto keeps a
    # configured effort only if the saved tag permits that exact level.
    body_effort = output_config.pop("effort", None)
    gateway_effort = extra.pop("reasoning_effort", None)
    configured_effort = extra.pop("effort", None) or gateway_effort or body_effort
    if effort is None and configured_effort in (codex_efforts(cfg, model) or ()):
        effort = configured_effort
    field = tag.get("anthropic_effort_field") or "output_config"

    # Request identity and history are owned by the model factory and serializer.
    for key in ("model", "messages", "system", "stream", "thinking", "thinking_budget",
                "budget_tokens", "enable_thinking"):
        extra.pop(key, None)
    if effort is not None:
        if field == "reasoning_effort":
            # A constructor/SDK kwarg named reasoning_effort is an alias for
            # output_config.effort in LangChain. SDK extra_body stays on the wire.
            extra["reasoning_effort"] = effort
        else:
            output_config["effort"] = effort
    if output_config:
        kwargs["output_config"] = output_config
    if "betas" in extra:
        kwargs["betas"] = extra.pop("betas")
    if extra:
        kwargs["model_kwargs"] = {"extra_body": extra}


def build_model(
    provider_id: str,
    model_name: str | None = None,
    enable_search: bool | None = None,
    session_id: str | None = None,
    thinking_effort: str | None = None,
    *,
    max_retries: int = 6,
):
    """Return a LangChain chat model for the given provider id.

    `model_name` overrides the provider's configured default/model.
    ``thinking_effort``("off"/"low"/"medium"/"high";None="auto" 跟随配置)按
    协议映射成 thinking 参数(thinking-effort-design §3)——anthropic 出
    budget_tokens、responses 出 reasoning.effort、compat 按方言。
    Raises ValueError if the provider is unknown, disabled, or missing a key.
    ``enable_search=False`` suppresses provider-side search. Set ``max_retries=0``
    when the caller needs to rebuild request inputs for each retry.

    Test seam: when ``GINNO_FAKE_LLM`` is set, return a deterministic
    ScriptedChatModel (script from ``GINNO_FAKE_LLM_SCRIPTS``) instead of a real
    provider. Off by default; has zero effect on the normal production path.
    """
    if os.environ.get("GINNO_FAKE_LLM"):
        import logging

        logging.getLogger(__name__).warning(
            "GINNO_FAKE_LLM is set — using a deterministic ScriptedChatModel "
            "instead of a real provider"
        )
        from .testing.fake_model import build_fake_model

        return build_fake_model()

    all_prov = prov_mod.load_providers()
    cfg = all_prov.get(provider_id)
    if not cfg:
        raise ValueError(f"unknown provider: {provider_id}")
    if not cfg.get("enabled"):
        raise ValueError(f"provider {provider_id} is disabled (enable it in Settings)")
    # A mask ("••••1234") or any non-ASCII character can only reach this far if
    # a settings write path persisted a display value instead of the secret.
    # Every protocol sends the key in a header, and httpx rejects non-ASCII
    # header values with a bare `UnicodeEncodeError: 'ascii' codec ...` raised
    # deep in its internals — fail here with something the user can act on.
    # env:VAR 引用在此解析（只在这里，不在配置读取层，避免 GET 回明文）
    cfg = dict(cfg)
    cfg["api_key"] = resolve_api_key(cfg.get("api_key"))
    _key = str(cfg.get("api_key") or "")
    if prov_mod.is_masked(_key) or not _key.isascii():
        raise ValueError(
            f"API key for {provider_id} is a mask placeholder or contains "
            "non-ASCII characters — re-enter the real key in Settings → Model API"
        )

    proto = cfg.get("protocol")
    # unified name resolution: explicit override → default_model/model field →
    # first entry of models[] (the v2 list form)
    model = (
        model_name
        or prov_mod.model_for_provider(all_prov, provider_id)
        or prov_mod.model_for_config(cfg)
    )
    temperature, max_tokens = _sampling(cfg)
    base_url = cfg.get("base_url") or None
    # 思考档位(设计 §3):一次解析三个分支共用;auto(None)时各分支维持
    # 现状(provider 配置的 enable_thinking 等继续生效)。
    effort = _effective_effort(cfg, model, thinking_effort)
    tag = codex_tag(cfg, model)
    codex = tag is not None

    from .model_history import model_endpoint, model_origin

    default_model = "claude-3-7-sonnet-20250219" if proto == "anthropic" else "gpt-4o"
    history_origin = model_origin(
        provider_id, model or default_model, model_endpoint(cfg), proto or "", "codex" if codex else "",
    )
    tier_provider = provider_id if model_service_tiers(cfg, model) else ""

    if proto == "anthropic":
        key = cfg.get("api_key")
        if not key:
            raise ValueError("Anthropic API key is empty — fill it in Settings → Model API")
        # Identify Ginno to gateways: langchain-anthropic stamps every request
        # with its own ``User-Agent: langchain-anthropic/<ver>`` (its
        # chat_models._USER_AGENT), so external gateways (magpie, cc-switch
        # usage views) attribute Ginno's traffic to "langchain-anthropic".
        # User-supplied default_headers are merged OVER these by
        # langchain-anthropic, so ours win here. bearer_auth's Authorization
        # rides on the same dict instead of replacing the UA.
        default_headers: dict[str, str] = {"User-Agent": ginno_user_agent()}
        # Session affinity for external gateways (magpie etc.): magpie reads
        # x-session-id ahead of its content-fingerprint fallback, giving
        # exact per-session routing (incl. subagent isolation — each subagent
        # is its own ginno session_id) instead of first-user-message hashing.
        if session_id:
            default_headers["x-session-id"] = session_id
        if cfg.get("bearer_auth"):
            default_headers["Authorization"] = f"Bearer {key}"
        # Anthropic 协议必须显式 max_tokens:_sampling 的 None(0=不传,端点
        # 自决)在这里没有"不传"可走,退回老默认 4096。
        mt = max_tokens if (max_tokens is not None and max_tokens > 0) else 4096
        chat_kwargs: dict[str, Any] = dict(
            model=model or default_model,
            history_origin=history_origin,
            ginno_context_window=prov_mod.context_window_for(cfg, model),
            api_key=key,
            base_url=base_url,
            temperature=temperature if temperature is not None else 0.7,
            max_tokens=mt,
            streaming=True,
            timeout=_chat_timeout(cfg),
            max_retries=max_retries,
            default_headers=default_headers,
        )
        # extra_body 透传（2026-11-04）：网关私有参数（如 enable_thinking、
        # top_k 等非规范字段）经 model_kwargs 原样进请求 body。
        extra_body = cfg.get("extra_body")
        if tag is not None:
            _configure_codex_anthropic(chat_kwargs, cfg, model, tag, effort)
        elif isinstance(extra_body, dict) and extra_body:
            chat_kwargs["model_kwargs"] = {**extra_body}
        if effort and not codex:
            # 参数风格覆写（2026-11-04 Magpie/TestChannel 实案）：Qwen 套
            # Anthropic 壳的网关只吃 `reasoning_effort`，且服务端会自动注入
            # effort——任何 `thinking` 参数都触发 400 「cannot be set
            # simultaneously」。cfg["thinking_param_style"]="reasoning_effort"
            # 时改走 effort 直传，不发 thinking 块参数。
            if str(cfg.get("thinking_param_style") or "") == "reasoning_effort":
                # LangChain aliases the constructor kwarg to output_config.effort.
                # Only gateways explicitly requesting this wire format bypass it.
                options = chat_kwargs.setdefault("model_kwargs", {})
                options["extra_body"] = {
                    **(options.get("extra_body") or {}),
                    "reasoning_effort": "minimal" if effort == "off" else effort,
                }
            elif effort == "off":
                # 显式关(网关可能默认开);多数 Claude 模型等价于不传。
                chat_kwargs["thinking"] = {"type": "disabled"}
            else:
                budget = thinking_budgets(cfg)[effort]
                chat_kwargs["thinking"] = {"type": "enabled", "budget_tokens": budget}
                # Anthropic 约束:开思考时 temperature 必须 1,且 max_tokens
                # 必须大于 budget —— 抬到 max(现值, budget + 4096) 保证成立
                #(mt 为 4096 fallback 时同样被抬升;budget 预留余量)。
                chat_kwargs["temperature"] = 1.0
                chat_kwargs["max_tokens"] = max(
                    int(chat_kwargs.get("max_tokens") or 0), budget + 4096
                )
        m = _healing_chat_anthropic()(**chat_kwargs)
        if enable_search is not False and server_web_search_on(cfg):
            m = _anthropic_with_server_search(m, cfg)
        return m

    if proto == "openai-responses":
        # Official OpenAI Responses API (and Responses-compatible gateways).
        # org_id → openai_organization (official OpenAI only); the compat
        # extra_body switches (enable_search/enable_thinking) have no
        # Responses equivalent here.
        chat_kw: dict[str, Any] = dict(
            model=model or default_model,
            history_origin=history_origin,
            ginno_context_window=prov_mod.context_window_for(cfg, model),
            service_tier_provider=tier_provider,
            api_key=cfg.get("api_key") or "not-needed",
            base_url=base_url or "https://api.openai.com/v1",
            temperature=None if codex else (temperature if temperature is not None else 0.7),
            streaming=True,
            timeout=_chat_timeout(cfg),
            max_retries=max_retries,
            use_responses_api=True,
            image_generation_model=(
                cfg.get("image_generation_model") or prov_mod.DEFAULT_IMAGE_GENERATION_MODEL
            ) if cfg.get("enable_image_generation") is True else "",
        )
        if max_tokens:  # None(0=不传)不传——openai 协议不强制,端点自决
            chat_kw["max_tokens"] = max_tokens
        if cfg.get("org_id"):
            chat_kw["openai_organization"] = cfg["org_id"]
        # Same gateway-identity override as the anthropic branch above: the
        # openai SDK stamps AsyncOpenAI/Python, which magpie attributes to
        # "AsyncOpenAI". SDK default_headers merge over its own UA, so ours wins.
        default_headers = {"User-Agent": ginno_user_agent()}
        if session_id:
            default_headers["x-session-id"] = session_id
        chat_kw["default_headers"] = default_headers
        if effort:
            # Responses API:langchain-openai 把 reasoning_effort 转成
            # reasoning={"effort": ...};off 映射 minimal(o 系/gpt-5 系最低
            # 档)。不支持思考的模型由端点报错透传错误卡(设计 §7)。
            chat_kw["reasoning_effort"] = "minimal" if effort == "off" else effort
        return _responses_chat_openai()(**chat_kw)

    # openai / openai-compatible
    key = cfg.get("api_key") or ""
    if proto == "openai" and not base_url:
        base_url = "https://api.openai.com/v1"
    chat_kw: dict[str, Any] = dict(
        model=model or default_model,
        history_origin=history_origin,
        ginno_context_window=prov_mod.context_window_for(cfg, model),
        service_tier_provider=tier_provider,
        api_key=key or "not-needed",
        base_url=base_url,
        temperature=None if codex else (temperature if temperature is not None else 0.7),
        streaming=True,
        timeout=_chat_timeout(cfg),
        max_retries=max_retries,
    )
    if max_tokens:  # None(0=不传)不传——openai 协议不强制,端点自决
        chat_kw["max_tokens"] = max_tokens
    # Pin tagged chat models and plain Astra 6.3 even when tools trigger SDK auto-routing.
    # Keep SDK routing for legacy untagged routes (Sol streams summaries via Responses).
    if codex or model_capabilities(model).get("pin_chat_completions"):
        chat_kw["use_responses_api"] = False
    # OpenAI-compatible gateway switches, forwarded verbatim into the request
    # body via `extra_body` (langchain-openai passes it through untouched):
    # - `enable_search` (None = follow the provider config) lets gateways such
    #   as Qwen / DashScope compatible-mode run the model's built-in web search.
    # - `enable_thinking` turns on thinking mode for hybrid-thinking models
    #   (Qwen3 commercial line defaults to OFF server-side); the endpoint then
    #   streams `reasoning_content` deltas, which ReasoningChatOpenAI below
    #   re-attaches to additional_kwargs for the thinking.delta pipeline.
    extra_body: dict[str, Any] = {}
    es = cfg.get("enable_search") if enable_search is None else enable_search
    if es and not codex:
        extra_body["enable_search"] = True
    # 方言提前判定（auto 分支也要用）：见下方 zhipu 的 enable_thinking=False 处理。
    dialect = thinking_dialect(cfg, model)
    if effort:
        # 会话档位覆盖 provider 配置(设计 §3):有档位时 cfg.enable_thinking
        # 不再参与;方言决定参数形状。
        if codex:
            chat_kw["reasoning_effort"] = effort
        elif dialect == "qwen":
            # DashScope 兼容模式:开关 + 预算(商业版 qwen3 系)。
            if effort == "off":
                extra_body["enable_thinking"] = False
            else:
                extra_body["enable_thinking"] = True
                extra_body["thinking_budget"] = thinking_budgets(cfg)[effort]
        elif dialect == "zhipu":
            # Zhipu 官方兼容层：reasoning_effort 形状，值域含 none（真关）。
            # off 绝不能落 minimal——实测 minimal 仍回 38 字思考，「关不掉」
            # 正是 2026-11-22 会话 1821ce8 报障；none 实测 0 字。
            chat_kw["reasoning_effort"] = "none" if effort == "off" else effort
        elif dialect == "glm":
            # GLM(bigmodel)只有开关,无预算概念:off=关,其余全落开。
            extra_body["thinking"] = {
                "type": "disabled" if effort == "off" else "enabled"
            }
        else:
            # deepseek / generic:尽力透传 reasoning_effort(chat completions
            # 参数);不支持的老网关报错原文回错误卡,用户可回落 auto。
            chat_kw["reasoning_effort"] = "minimal" if effort == "off" else effort
    elif not codex and cfg.get("enable_thinking"):
        extra_body["enable_thinking"] = True
    elif not codex and dialect == "zhipu" and cfg.get("enable_thinking") is False:
        # auto 跟随配置（2026-11-22 补）：zhipu 上游默认开思考，配置
        # enable_thinking=false 的意图是关——显式落 none，否则 auto 档
        # 发不出任何参数、上游照常思考，与 off 一样「改了没反应」。
        chat_kw["reasoning_effort"] = "none"
    if extra_body:
        chat_kw["extra_body"] = extra_body
    # Same gateway-identity override as the anthropic branch above: the
    # openai SDK stamps AsyncOpenAI/Python, which magpie attributes to
    # "AsyncOpenAI". SDK default_headers merge over its own UA, so ours wins.
    default_headers = {"User-Agent": ginno_user_agent()}
    if session_id:
        default_headers["x-session-id"] = session_id
    chat_kw["default_headers"] = default_headers
    # Reasoning round-trip (see _replay_reasoning_content): on for
    # openai-compatible gateways (DeepSeek thinking mode requires it, Qwen
    # ignores it), off for the official OpenAI endpoint. An explicit
    # ``reasoning_passthrough`` in the config wins — the escape hatch for a
    # gateway that rejects the non-standard field.
    passthrough = cfg.get("reasoning_passthrough")
    chat_kw["reasoning_passthrough"] = (
        (proto == "openai-compatible" and not codex) if passthrough is None else bool(passthrough)
    )
    return _reasoning_chat_openai()(**chat_kw)


def build_model_by_name(model_name: str):
    """Build a chat model from a bare model name (master-plan §2.2 checklist M).

    ``extract_model`` in a DSL node is a single string (e.g. a cheap model id),
    but ``build_model`` keys on config id. Resolve the name to a config:
    (1) an enabled config that lists the name in its ``models[]`` (or as its
        default model — covers legacy records that only carry ``model``/
        ``default_model`` without a list),
    (2) an enabled config whose *id* equals the name,
    (3) the default config with the name passed as a model override.
    """
    all_prov = prov_mod.load_providers()
    for pid, cfg in all_prov.items():
        if not cfg.get("enabled"):
            continue
        known = set(cfg.get("models") or [])
        for key in ("default_model", "model"):
            if cfg.get(key):
                known.add(cfg[key])
        if model_name in known:
            return build_model(pid, model_name)
    if model_name in all_prov and all_prov[model_name].get("enabled"):
        return build_model(model_name)
    default = prov_mod.get_default_provider()
    return build_model(default, model_name)
