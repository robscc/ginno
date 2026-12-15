"""Persistent reasoning is an explicit preference of a local chat binding."""

from typing import Literal

from fastapi import HTTPException

from .model_tags import codex_tag, model_capabilities
from .service_tier import local_chat

ReasoningMode = Literal["standard", "persistent"]


def supports_persistent(cfg: dict | None, model: str | None) -> bool:
    return bool(
        cfg
        and cfg.get("enabled")
        and cfg.get("protocol") == "openai-responses"
        and cfg.get("kind", "chat") == "chat"
        and codex_tag(cfg, model)
        and model_capabilities(model).get("persistent_reasoning") is True
    )


def session_mode(meta: dict, cfg: dict | None, model: str | None) -> ReasoningMode:
    if (
        meta.get("reasoning_mode") == "persistent"
        and local_chat(meta)
        and meta.get("thinking_effort") in (None, "auto")
        and supports_persistent(cfg, model)
    ):
        return "persistent"
    return "standard"


def check_persistent(
    cfg: dict | None, model: str | None, effort: str | None, *, eligible: bool
) -> None:
    if not eligible or not supports_persistent(cfg, model):
        raise HTTPException(422, detail={"ok": False, "code": "reasoning_mode_not_supported"})
    if effort is not None and effort.strip().lower() != "auto":
        raise HTTPException(422, detail={"ok": False, "code": "reasoning_mode_effort_conflict"})


def persistent_chat(session_id: str, model) -> bool:
    """Only the main graph gets the option. Never mutate the shared summary model."""
    from . import providers, server_shared
    from .service_tier import _binding_origin

    session = server_shared._SESSIONS.get(session_id)
    if not session or session.get("reasoning_mode") != "persistent":
        return False
    provider, name = session["model_provider"], session["model_name"]
    cfg = providers.load_providers().get(provider)
    if (
        session.get("model") is not model
        or session_mode(session, cfg, name) != "persistent"
        or getattr(model, "history_origin", None) != _binding_origin(provider, name, cfg)
    ):
        raise ValueError("持续推理的模型绑定已失效，请重新选择支持持续推理的 Responses 模型。")
    return True


def continuation(messages: list, session_id: str) -> tuple[list, str | None]:
    """Stored Responses continuation. New user turns replay their local context."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from .graph_messages import is_midturn_injected

    for i in range(len(messages) - 1, -1, -1):
        message = messages[i]
        if isinstance(message, HumanMessage) and not is_midturn_injected(message):
            break
        if isinstance(message, AIMessage):
            if message.additional_kwargs.get("ginno_persistent_session") != session_id:
                break
            previous = message.response_metadata.get("id")
            if not previous:
                raise ValueError("持续推理无法续接，网关未返回 Responses ID。")
            instructions = [m for m in messages[:i] if isinstance(m, SystemMessage)]
            return [*instructions, *messages[i + 1 :]], previous
    return messages, None


def persistent_payload(payload: dict, previous: str | None) -> None:
    # Append after LangChain converts local tool schemas. clock is hosted and
    # must never become a function dispatched by the local tools node.
    if payload.get("reasoning_effort") or (payload.get("reasoning") or {}).get("effort"):
        raise ValueError("持续推理与固定思考档位互斥。")
    payload["reasoning"] = {"experimental": {"persistent": {"deadline": "24h"}}}
    payload["tools"] = [
        *(t for t in payload.get("tools", []) if t["type"] != "clock"),
        {"type": "clock"},
    ]
    if previous:
        payload["previous_response_id"] = previous


def record_response(result, session_id: str) -> None:
    meta = result.response_metadata
    if meta.get("status") == "incomplete" or meta.get("incomplete_details"):
        raise ValueError(f"持续推理未完成：{meta.get('incomplete_details')}")
    if result.tool_calls and not meta.get("id"):
        raise ValueError("持续推理无法续接，网关未返回 Responses ID。")
    result.additional_kwargs["ginno_persistent_session"] = session_id


class CheckedResponses:
    """Check the raw SDK stream before LangChain discards hosted timing items."""

    def __init__(self, responses):
        self.responses = responses

    async def create(self, **payload):
        from contextlib import asynccontextmanager

        stream = await self.responses.create(**payload)

        async def events(source):
            activated = bool(payload.get("previous_response_id"))
            finished = False
            async for event in source:
                if (
                    event.type == "response.output_item.done"
                    and event.item.type == "reasoning_deadline"
                ):
                    activated = True
                if event.type == "response.completed":
                    finished = True
                    if not activated and not any(
                        item.type == "reasoning_deadline" for item in event.response.output
                    ):
                        raise ValueError("网关未确认持续推理，响应缺少 reasoning_deadline。")
                elif event.type == "response.incomplete":
                    finished = True
                yield event
            if not finished:
                raise ValueError("持续推理响应流提前中断。")

        @asynccontextmanager
        async def checked():
            async with stream as source:
                yield events(source)

        return checked()
