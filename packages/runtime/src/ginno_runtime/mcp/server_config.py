"""MCP server config model (split out of ``mcp/registry.py``).

Pure structural move: ``MCPServerConfig`` (+ its ``from_dict`` parser), the
default call timeout and the connect-error compactor. ``mcp.registry``
re-exports every name here, so ``from ginno_runtime.mcp.registry import
MCPServerConfig`` keeps working. The logger keeps the historical name
(``ginno_runtime.mcp.registry``) so existing log filters/caplog assertions on
that name still see the config warnings.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("ginno_runtime.mcp.registry")
DEFAULT_CALL_TIMEOUT = 600.0


def _compact_connect_error(e: BaseException) -> str:
    """连接失败根因压成单行（设置页状态展示用）。

    MCP 客户端经 anyio TaskGroup + httpx/httpcore 多层包装，异常组外层
    只会说 "unhandled errors in a TaskGroup"，真正的原因（如
    httpx.ConnectError: DNS 解析失败）在最内层——逐层剥到叶子再取。
    """
    while isinstance(e, BaseExceptionGroup):
        e = e.exceptions[0]
    text = f"{type(e).__name__}: {e}".strip()
    return text[:300]

@dataclass
class MCPServerConfig:
    name: str
    transport: str  # stdio | sse | streamable-http
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    # HTTP 类 transport 的自定义请求头（鉴权 token 等）。2026-10-27 前只
    # 解析不发送——zhishui 的 Knowledge-Token 配了但从未上线，服务端报
    # missing JWT（session 450c6d15）。值为非字符串时 str() 归一。
    headers: dict[str, str] | None = field(default=None, repr=False)
    # 远程服务器的 OAuth 登录（实验）：auth="oauth" 时经授权码 + PKCE 取令牌；
    # 未配置 client id 则走动态注册。令牌存 ~/.ginno/mcp/oauth/<name>.json。
    auth: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = field(default=None, repr=False)
    oauth_scope: str | None = None
    connect_timeout: float = 15.0
    # 服务器级开关：False 时不建立连接、不注册任何工具（status 里仍可见）。
    enabled: bool = True
    # 工具级黑名单：元素为服务器 tools/list 上报的原始工具名，命中者不包装
    # 进 graph（status 的 toolDetails 里仍完整可见，由前端打禁用标记）。
    disabled_tools: list[str] = field(default_factory=list)
    call_timeout: float = DEFAULT_CALL_TIMEOUT

    @classmethod
    def from_dict(cls, name: str, cfg: dict[str, Any]) -> "MCPServerConfig":
        # Accept both "transport" (our schema) and "type" (the Claude-style
        # mcpServers schema many configs in the wild use) — a streamable-http
        # server declared with "type" would otherwise fall back to stdio and
        # fail startup with "stdio requires command".
        #
        # Normalize the spelling too: configs in the wild spell the HTTP
        # transport as "streamable-http", "streamable_http", or
        # "Streamable_HTTP". Underscores/case variants used to raise
        # "unknown transport" at connect time, silently dropping the server's
        # tools (the 2026-08 web-search server never registered because its
        # config said "streamable_http"). Valid transports carry no
        # underscores, so fold them to hyphens + lowercase.
        transport = str(cfg.get("transport") or cfg.get("type") or "stdio")
        transport = transport.strip().lower().replace("_", "-")
        # disabled_tools 容忍 null / 非数组（历史手编配置常见），逐元素转
        # str 防御数字型工具名；enabled 只认显式 false 为关闭（缺省即开启）。
        raw_disabled = cfg.get("disabled_tools")
        disabled_tools = [str(x) for x in raw_disabled] if isinstance(raw_disabled, list) else []
        raw_headers = cfg.get("headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items() if str(v).strip()}
            if isinstance(raw_headers, dict)
            else None
        )
        raw_timeout = cfg.get("call_timeout", DEFAULT_CALL_TIMEOUT)
        try:
            call_timeout = float(raw_timeout)
        except (TypeError, ValueError, OverflowError):
            call_timeout = 0.0
        if isinstance(raw_timeout, bool) or not math.isfinite(call_timeout) or call_timeout <= 0:
            log.warning("mcp[%s] invalid call_timeout; using %g seconds", name, DEFAULT_CALL_TIMEOUT)
            call_timeout = DEFAULT_CALL_TIMEOUT
        return cls(
            name=name,
            transport=transport,
            command=cfg.get("command"),
            args=cfg.get("args", []),
            env=cfg.get("env"),
            url=cfg.get("url"),
            headers=headers,
            auth=str(cfg.get("auth") or "").strip().lower() or None,
            oauth_client_id=(str(cfg.get("oauth_client_id")).strip() or None) if cfg.get("oauth_client_id") else None,
            oauth_client_secret=(str(cfg.get("oauth_client_secret")) or None) if cfg.get("oauth_client_secret") is not None else None,
            oauth_scope=(str(cfg.get("oauth_scope")).strip() or None) if cfg.get("oauth_scope") else None,
            connect_timeout=float(cfg.get("connect_timeout", 15.0)),
            enabled=bool(cfg.get("enabled", True)),
            disabled_tools=disabled_tools,
            call_timeout=call_timeout,
        )
