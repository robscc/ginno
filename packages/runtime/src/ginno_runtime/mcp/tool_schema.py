"""MCP tool metadata → LangChain/pydantic argument schema helpers.

Split out of ``mcp/registry.py`` (pure structural move — no behavior change):
the graph-facing tool-name formatter, the MCP Apps ``_meta.ui`` reader, the
content-block text extractor, the settings-page tool detail row and the JSON
schema → pydantic model converter that drives the provider-facing tool schema.
``mcp.registry`` re-exports every name here (``api/mcp_apps.py`` reads
``registry._full_tool_name``), so the historical namespace is unchanged.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, BeforeValidator, Field, create_model
from typing_extensions import Annotated

from ginno_runtime import jsonx as json

from . import naming as mcp_naming


def _full_tool_name(server_name: str, tool_name: str) -> str:
    """Graph-facing name of one MCP tool. Single source of truth — used by
    the langchain wrapper AND by cheap name-only comparisons, so the two can
    never drift (2026-08-10: comparing raw vs wrapped names would have made
    the per-turn graph-refresh fingerprint mismatch on EVERY turn).

    ASCII 化规则在 ``mcp/naming.py``（2026-10-23：中文服务器名拼进工具名会让
    provider 以 400 拒绝整个 turn）。"""
    return mcp_naming.full_tool_name(server_name, tool_name)

def _unpack_rw(ctx_res: tuple) -> tuple[Any, Any]:
    """MCP clients return (read, write) or (read, write, extra) — be tolerant."""
    if len(ctx_res) == 2:
        return ctx_res[0], ctx_res[1]
    return ctx_res[0], ctx_res[1]

def _tool_ui(mcp_tool: Any) -> dict[str, Any] | None:
    """MCP Apps 扩展（modelcontextprotocol.io/extensions/apps）：tool
    description 的 ``_meta.ui`` 块（``{resourceUri, csp, permissions}``）。

    SDK ``mcp.types.Tool`` 把线上的 ``_meta`` 映射为 ``meta`` 字段；非 SDK
    对象（FakeTool 等）兜底认 ``_meta`` 属性。非 dict / 无 ui 块返回 None。
    """
    meta = getattr(mcp_tool, "meta", None)
    if meta is None:
        meta = getattr(mcp_tool, "_meta", None)
    if not isinstance(meta, dict):
        return None
    ui = meta.get("ui")
    return ui if isinstance(ui, dict) and ui else None

def _visible_to(tool: Any, audience: str) -> bool:
    visibility = (_tool_ui(tool) or {}).get("visibility", ["app", "model"])
    return (isinstance(visibility, list) and audience in visibility
            and all(value in ("app", "model") for value in visibility))


def _content_texts(contents: list) -> list[str]:
    """CallToolResult.content → 纯文本块列表（text 原样、其余 model_dump）。

    graph 工具包装器（模型视角，\\n join）与 /api/mcp/call（app 视角，
    逐块返回）共用，保证两条路径对同一结果产出一致的内容。
    """
    texts: list[str] = []
    for c in contents:
        text = getattr(c, "text", None)
        if text:
            texts.append(text)
        else:
            texts.append(json.dumps(c.model_dump() if hasattr(c, "model_dump") else str(c)))
    return texts

def _tool_detail(mcp_tool: Any, server_name: str = "") -> dict[str, Any]:
    """单个工具的设置页详情（GET /api/mcp status[].toolDetails 元素）。

    annotations 的 readOnlyHint/destructiveHint 是 MCP 的可选 hint：旧版 SDK
    或未声明 annotations 的工具按「未知 → False」处理（不凭空宣称只读/危险），
    前端只做展示，不依赖它做权限决策。

    ``fullName`` 是 graph 面向名（ASCII slug，见 naming.py）——前端不要自己
    拼，否则中文服务器名会拼出与运行时不一致的名字。
    """
    ann = getattr(mcp_tool, "annotations", None)
    return {
        "name": mcp_tool.name,
        "fullName": _full_tool_name(server_name, mcp_tool.name) if server_name else None,
        "description": getattr(mcp_tool, "description", None),
        "readOnly": bool(getattr(ann, "readOnlyHint", False)) if ann is not None else False,
        "destructive": bool(getattr(ann, "destructiveHint", False)) if ann is not None else False,
    }


def _string_annotation(v: Any) -> Any:
    """BeforeValidator for string fields: bare numeric model output → str.

    The symmetric half of the 2026-11-07 incident: a server declaring
    ``{"type": "string"}`` (ids, names...) gets "expected string, received
    number" when the model emits ``123`` — pydantic v2 lax mode does NOT
    coerce int/float→str, so restore it here (bool is an int subclass but a
    stringly "true" is not worth guessing; leave it to fail validation).
    """
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return v


_STRING_FIELD = Annotated[str, BeforeValidator(_string_annotation)]

_JSON_TYPE_ANNOTATIONS: dict[str, Any] = {
    "number": float,
    "integer": int,
    "boolean": bool,
    "string": _STRING_FIELD,
    # array/object deliberately NOT mapped (stay Any): the legacy
    # list/dict→json.dumps canonicalization in _wrap_tool._arun depends on
    # receiving raw values, and the server validates nested shapes anyway.
}


def _schema_annotation(prop: Any) -> Any:
    """JSON-schema property → pydantic annotation (Any fallback, never str).

    Type fidelity is the whole point (2026-11-07 "expected number, received
    string"): the annotation drives BOTH the provider-facing tool schema
    (``{"type": "number"}`` — an Any field drops the type and models emit
    stringly-typed numbers) and pydantic's lax validation, which restores a
    stringly value ("139.7449") to the declared type before the MCP server
    sees it. Handles ``"type": ["number", "null"]`` and single-branch
    ``anyOf``; anything ambiguous falls back to Any (pass-through, no
    flattening).
    """
    if not isinstance(prop, dict):
        return Any
    t = prop.get("type")
    if isinstance(t, list):  # union with null, e.g. ["number", "null"]
        t = next((x for x in t if x != "null"), None)
    if t is None:
        any_of = prop.get("anyOf")
        if isinstance(any_of, list):
            branches = [a for a in any_of if isinstance(a, dict) and a.get("type") != "null"]
            if len(branches) == 1:
                return _schema_annotation(branches[0])
        # A string enum with no explicit type still means string.
        enum = prop.get("enum")
        if isinstance(enum, list) and enum and all(isinstance(x, str) for x in enum):
            return _STRING_FIELD
        return Any
    return _JSON_TYPE_ANNOTATIONS.get(t, Any)


def _schema_to_model(name: str, schema: dict) -> type[BaseModel]:
    """Convert a JSON schema dict into a pydantic model for LangChain tool args.

    Field annotations come from the JSON schema's declared types via
    ``_schema_annotation`` (see the 2026-11-07 incident notes there);
    descriptions ride along so the provider schema keeps them. Anything
    unrecognized stays Any — pass-through, never a blanket str that would
    silently flatten types.
    """
    props = (schema or {}).get("properties", {}) or {}
    required = set((schema or {}).get("required", []) or [])

    fields: dict[str, Any] = {}
    for k, v in props.items():
        annotation = _schema_annotation(v)
        description = v.get("description") if isinstance(v, dict) else None
        if k in required:
            fields[k] = (
                (annotation, Field(..., description=description)) if description else (annotation, ...)
            )
        else:
            fields[k] = (annotation, Field(default=None, description=description))

    return create_model(f"{name}_Args", **fields)
