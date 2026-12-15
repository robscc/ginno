"""Codex chat service tiers, separate from reasoning effort."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from . import providers
from .model_history import model_endpoint, model_origin
from .model_tags import codex_tag, model_capabilities, official_openai

ServiceTier = Literal["follow", "default", "priority", "ultrafast"]


class TurnServiceTier(TypedDict):
    origin: str
    tier: ServiceTier


def local_chat(session: dict) -> bool:
    return (session.get("type") in (None, "main", "quick")
            and not session.get("remote_peer") and not session.get("channel"))


def model_service_tiers(cfg: dict | None, model: str | None) -> tuple[ServiceTier, ...]:
    tag = codex_tag(cfg, model)
    if not cfg or not cfg.get("enabled") or tag is None:
        return ()
    protocol = cfg.get("protocol")
    if protocol not in ("openai-responses", "openai-compatible", "openai"):
        return ()
    try:
        official = official_openai(cfg)
    except ValueError:
        return ()
    tiers: tuple[ServiceTier, ...] = ("follow", "default", "priority")
    ultrafast = model_capabilities(model).get("ultrafast", True)
    if official:
        ultrafast = ultrafast and protocol == "openai-responses"
    elif isinstance(tag.get("ultrafast"), bool):
        ultrafast = tag["ultrafast"]
    return (*tiers, "ultrafast") if ultrafast else tiers


def normalize_session_tier(session: dict, cfg: dict | None, model: str | None) -> ServiceTier:
    tier = session.get("service_tier")
    return tier if local_chat(session) and tier in model_service_tiers(cfg, model) else "follow"


def _binding_origin(provider: str, model: str, cfg: dict) -> str:
    return model_origin(provider, model, model_endpoint(cfg), cfg["protocol"], "codex")


def snapshot(session: dict) -> TurnServiceTier | None:
    if not local_chat(session) or session.get("service_tier") not in ("default", "priority", "ultrafast"):
        return None
    provider = session.get("model_provider")
    model = session.get("model_name")
    cfg = providers.load_providers().get(provider)
    tier = normalize_session_tier(session, cfg, model)
    if tier == "follow" or not cfg or not provider or not model:
        return None
    return {"origin": _binding_origin(provider, model, cfg), "tier": tier}


def request_options(bound: Any, turn_tier: TurnServiceTier | None) -> dict[str, str]:
    if not turn_tier:
        return {}
    model = getattr(bound, "bound", bound)
    origin = turn_tier.get("origin")
    if not origin or getattr(model, "history_origin", None) != origin:
        return {}
    provider = getattr(model, "service_tier_provider", None)
    name = getattr(model, "model_name", None)
    if not provider or not name:
        return {}
    tier = turn_tier.get("tier")
    cfg = providers.load_providers().get(provider)
    if (tier in ("default", "priority", "ultrafast") and cfg and tier in model_service_tiers(cfg, name)
            and _binding_origin(provider, name, cfg) == origin):
        return {"service_tier": tier}
    return {}
