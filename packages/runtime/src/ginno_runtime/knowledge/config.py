"""Read and update the knowledge block in settings.json."""

from __future__ import annotations

from dataclasses import asdict, fields, replace
from typing import Any

from .. import settings_store
from .types import KnowledgeConfig


def _read_settings() -> dict[str, Any]:
    return settings_store.read_settings()


def load_knowledge_config(settings: dict[str, Any] | None = None) -> KnowledgeConfig:
    """Return a KnowledgeConfig with stored values merged over dataclass defaults."""
    settings = settings if settings is not None else _read_settings()
    stored = settings.get("knowledge", {}) or {}
    known = {f.name for f in fields(KnowledgeConfig)}
    kwargs = {k: v for k, v in stored.items() if k in known}
    return KnowledgeConfig(**kwargs)


def save_knowledge_config(cfg: KnowledgeConfig) -> None:
    update_knowledge_config(asdict(cfg))


def update_knowledge_config(data: dict, *, importing: bool = False) -> None:
    """Merge the patch against the latest preferences within the writer lock."""
    known = {field.name for field in fields(KnowledgeConfig)}
    patch = {key: value for key, value in data.items() if key in known}

    def mutate(settings: dict[str, Any]) -> dict[str, Any]:
        current = load_knowledge_config(settings)
        if importing and not current.vault_path:
            patch.setdefault("auto_inject", False)
        settings["knowledge"] = asdict(replace(current, **patch))
        return settings

    settings_store.update(mutate)
