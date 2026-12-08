"""Bounded MCP tool-result projection for interactive app hosts."""

from typing import Any

from .. import jsonx as json

_INSTANCE_META = "io.ginno/previewInstanceId"
_MAX_APP_RESULT_BYTES = 64 * 1024


def app_result(server: str, tool: str, ui: dict | None, result: Any, *, read_only: bool = False) -> dict | None:
    """Preserve the display payload separately from the model's text result."""
    uri = (ui or {}).get("resourceUri")
    if not isinstance(uri, str) or not uri.startswith("ui://") or getattr(result, "isError", False):
        return None
    meta = getattr(result, "meta", None) or {}
    instance = meta.get(_INSTANCE_META)
    if _INSTANCE_META in meta and (not isinstance(instance, str) or not 0 < len(instance) <= 128):
        return None
    payload = {
        "content": [
            block.model_dump(mode="json", by_alias=True, exclude_none=True)
            for block in (getattr(result, "content", None) or [])
        ],
    }
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        payload["structuredContent"] = structured
    update = {"server": server, "tool": tool, "resourceUri": uri, "result": payload}
    if read_only:
        update["readOnly"] = True
    if instance is not None:
        update["instanceId"] = instance
    if len(json.dumps(update, ensure_ascii=False).encode("utf-8")) > _MAX_APP_RESULT_BYTES:
        return None
    return update


def message_app_result(message: Any) -> dict | None:
    if getattr(message, "status", None) == "error":
        return None
    artifact = getattr(message, "artifact", None)
    update = artifact.get("ginno_mcp_app") if isinstance(artifact, dict) else None
    return update if isinstance(update, dict) else None
