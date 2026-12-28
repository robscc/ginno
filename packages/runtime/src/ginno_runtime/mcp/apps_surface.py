"""MCP Apps registry surface: ``ui://`` resource reading + app-initiated calls.

Split out of ``mcp/registry.py`` (pure structural move — no behavior change).
These methods only read the registry's live-connection map, so they ride a
mixin that :class:`ginno_runtime.mcp.registry.MCPRegistry` inherits;
``api/mcp_apps.py`` keeps calling them on the registry instance.

``_resolve_live`` is looked up on the registry module at CALL time (lazy
import inside ``_live_for``) so the historical patch surface
``monkeypatch.setattr(registry, "_resolve_live", ...)`` keeps taking effect.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

from .app_results import app_result
from .errors import MCPNotConnectedError
from .tool_schema import _content_texts, _full_tool_name, _tool_ui, _visible_to

if TYPE_CHECKING:  # annotation only — the registry imports this module
    from .registry import _LiveServer


def _app_entry(tool: Any) -> dict[str, str] | None:
    """Opt-in, argument-free read entry. Never infer a launcher from the last call."""
    meta = getattr(tool, "meta", None) or getattr(tool, "_meta", None)
    app = meta.get("io.ginno/app") if isinstance(meta, dict) else None
    if not isinstance(app, dict) or app.get("version") != 1 or app.get("launch") != "entry-read":
        return None
    title = app.get("title")
    ui = _tool_ui(tool) or {}
    schema = getattr(tool, "inputSchema", None)
    if (not isinstance(title, str) or not title.strip() or len(title) > 60 or not title.isprintable()
            or not str(ui.get("resourceUri")).startswith("ui://")
            or not _visible_to(tool, "app")
            or not isinstance(schema, dict) or schema.get("required")
            or getattr(getattr(tool, "annotations", None), "readOnlyHint", None) is not True):
        return None
    return {"name": tool.name, "title": title.strip()}


class MCPAppsMixin:

    # ------------------------------------------------------------------ #
    # MCP Apps（docs/mcp-apps-design.md §2）：ui:// resource 读取与 app
    # 发起的工具回调。api/mcp_apps.py 是唯一消费方。
    # ------------------------------------------------------------------ #

    def _live_for(self, server_name: str) -> "_LiveServer | None":
        """Resolve the CURRENT live session for a server.

        语义与 _wrap_tool 的调用时解析一致（重连/reload 后旧 registry 实例
        自动路由到 server_shared._mcp 的新连接）：优先 shared 当前 registry
        的 _live，回退 self（单测、未挂 shared 的场景）。stdio/sse/http 同
        一 ClientSession——read_resource/call_tool 都走它，没有传输分叉。
        """
        from . import registry as _registry  # lazy: registry patch surface

        return _registry._resolve_live(server_name) or self._live.get(server_name)

    def find_tool_ui(self, server_name: str, graph_tool_name: str) -> dict[str, Any] | None:
        """``_meta.ui`` of one tool, addressed by its GRAPH-facing name.

        server 名是 mcp.json 的配置名，graph_tool_name 是图内全名
        （``mcp_<prefix>_<tool>``）——API/前端只持有全名，逐一与 live.tools
        的全名比对（naming.py 的 slug 化不可逆，不能剥前缀反解原始名）。
        工具不存在 / 无 ui 块 / server 未连 → None。
        """
        live = self._live_for(server_name)
        if live is None:
            return None
        for t in live._enabled_tools():
            if _full_tool_name(server_name, t.name) == graph_tool_name:
                return _tool_ui(t)
        return None

    def app_source_version(self, server_name: str) -> str | None:
        """Identify a configured source, regardless of which tool opened the UI."""
        from .background import _identity

        live = self._live_for(server_name)
        return _identity(live.config) if live and live.session is not None else None

    def tools_with_ui(self) -> dict[str, dict[str, Any]]:
        """轻量清单：graph 全名 → {server, tool, resourceUri, csp, permissions}。

        前端「工具块要不要渲染 app 卡」的判定数据源（GET /api/mcp/tools-with-ui）。
        包含启用的应用入口，app-only 不进入模型工具表。ui 块缺
        resourceUri 的不出现（没有可加载的 UI 就没有卡）。键序按全名排序，
        双端 diff/缓存友好。
        """
        out: dict[str, dict[str, Any]] = {}
        for name, live in self._live.items():
            if not live.config.enabled or live.session is None:
                continue
            for t in live._enabled_tools():
                ui = _tool_ui(t)
                if not ui or not ui.get("resourceUri"):
                    continue
                full = _full_tool_name(name, t.name)
                entry = _app_entry(t)
                if not entry and not _visible_to(t, "model"):
                    continue
                out[full] = {
                    **({"entry": entry} if entry else {}),
                    "server": name,
                    "tool": full,
                    "resourceUri": str(ui.get("resourceUri")),
                    "csp": ui.get("csp"),
                    "permissions": ui.get("permissions"),
                }
        return {k: out[k] for k in sorted(out)}

    async def read_resource(self, server_name: str, uri: str) -> str:
        """Read one resource of a server, contents joined into a string.

        MCP Apps 的 ``ui://`` resource 是 HTML 文本；TextResourceContents 取
        ``text``，BlobResourceContents（base64）解码为 UTF-8——blob 解码失败
        按 ValueError 抛出（不静默给 app 半截 HTML）。空 contents 同样抛错
        （前端拿到空字符串会渲染白卡，报错更诚实）。
        """
        live = self._live_for(server_name)
        session = live.session if live else None
        if session is None:
            raise MCPNotConnectedError(f"mcp server '{server_name}' is not connected")
        result = await session.read_resource(uri)
        parts: list[str] = []
        for c in getattr(result, "contents", None) or []:
            text = getattr(c, "text", None)
            if text is not None:
                parts.append(str(text))
                continue
            blob = getattr(c, "blob", None)
            if blob is not None:
                try:
                    parts.append(base64.b64decode(str(blob)).decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as e:
                    raise ValueError(f"resource {uri}: blob is not UTF-8 text ({e})") from e
        if not parts:
            raise ValueError(f"resource {uri} returned no contents")
        return "\n".join(parts)

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: dict | None
    ) -> dict[str, Any]:
        """Call a tool over the CURRENT live session (app-initiated path).

        与 _wrap_tool._arun 同一 ClientSession（_live_for 重连语义），但结果
        以结构化 dict 返回：``content`` 是 _content_texts 的逐块列表（app 视
        角不 join），``structured`` 透传 CallToolResult.structuredContent。
        调用方（api/mcp_apps.py）负责权限判定——这里不做任何 policy 检查。
        """
        live = self._live_for(server_name)
        session = live.session if live else None
        if session is None:
            raise MCPNotConnectedError(f"mcp server '{server_name}' is not connected")
        active = next((tool for tool in live._enabled_tools() if tool.name == tool_name), None)
        if active is None or not _visible_to(active, "app"):
            raise PermissionError("Tool is not available to MCP Apps")
        result = await live._request_tool(session, tool_name, dict(arguments or {}))
        texts = _content_texts(getattr(result, "content", None) or [])
        structured = getattr(result, "structuredContent", None)
        response = {"content": texts, "structured": structured}
        if getattr(result, "isError", False):
            response["isError"] = True
        if update := app_result(
            server_name, _full_tool_name(server_name, tool_name), _tool_ui(active), result,
            read_only=getattr(getattr(active, "annotations", None), "readOnlyHint", None) is True,
        ):
            response["mcpApp"] = update
        return response
