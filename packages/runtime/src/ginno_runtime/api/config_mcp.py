"""MCP server config endpoints (split out of api/config.py).

Routes register on the shared router from :mod:`api.config_router`; every name
is re-exported from :mod:`api.config`.
"""

from __future__ import annotations

import asyncio
import logging

from ginno_runtime import jsonx as json

from .. import paths
from .. import server_shared as shared
from ..mcp.registry import MCPRegistry

from .config_router import router

# Same logger name as the pre-split module (ginno_runtime.api.config).
log = logging.getLogger("ginno_runtime.api.config")

# ---- mcp ----

# Serialize the REST config snapshot with its existing in-place write.
_MCP_CONFIG_LOCK = asyncio.Lock()


@router.get("/api/mcp")
async def list_mcp(tools: bool = False) -> dict:
    """``?tools=1`` 才返回逐服务器明细（status[].disabledTools/toolDetails）。

    前端 5s 轮询走不带参的轻负载（status 只有 name/connected/tools/error/
    enabled/connectedAt），进工具 tab / 详情视图才带参取明细。
    """
    if not shared._mcp:
        return {"servers": [], "tools": [], "failed": [], "status": []}
    reg = shared._mcp
    # Lazy healing (2026-08-10 incident): a startup-time DNS/network blip
    # used to leave MCP dead until a manual reload or app restart. The UI
    # polls this endpoint, so opportunistically re-attempt failed servers
    # here — cooldown + busy-guard live inside retry_failed(); the task is
    # fire-and-forget so a hung server can never stall the settings page.
    if reg.has_pending_failures():
        shared.spawn_bg(reg.retry_failed())
    return {
        "servers": list(reg.ensure_loaded().keys()),
        "tools": reg.list_tools(),
        "failed": reg.failed_servers,
        # 逐服务器连接状态（设置页展示）：基础字段 + enabled/connectedAt，
        # ?tools=1 再追加 disabledTools/toolDetails（服务器/工具级开关契约）
        "status": reg.status(include_tools=tools),
    }


def _read_mcp_config() -> dict:
    p = paths.mcp_config_path()
    if not p.exists():
        return {"mcpServers": {}}
    try:
        return json.loads(p.read_text() or '{"mcpServers": {}}')
    except json.JSONDecodeError as e:
        # 损坏文件不能伪装成空配置：前端会把「空列表」当真值源做读改写，
        # 任何一次 PUT（toggle / 添加 / 导入）都会把用户的原配置整个覆盖
        # 掉。带上 parseError 让设置页锁写并横幅报警（Advanced 全文覆盖
        # 保存仍是修复通道）。
        return {"mcpServers": {}, "parseError": f"{type(e).__name__}: {e}"}


@router.get("/api/mcp/config")
async def get_mcp_config_endpoint() -> dict:
    async with _MCP_CONFIG_LOCK:
        return await asyncio.to_thread(_read_mcp_config)


@router.put("/api/mcp")
async def put_mcp_endpoint(data: dict) -> dict:
    async with _MCP_CONFIG_LOCK:
        paths.mcp_config_path().write_text(json.dumps(data, indent=2, ensure_ascii=False))
    # 落盘后热更新运行中 registry 的内存 configs（2026-10-09 开关无响应修复）。
    # 此前只写文件：status() 停留在 load() 时刻的旧 enabled，5s 轮询把前端
    # 乐观翻转的开关翻回去，reconnect?server= 也读旧配置而无法逐出已禁用的
    # 服务器。sync_configs 只热同步开关字段（enabled/disabled_tools）并驱离
    # disabled 服务器；连接参数变更仍由前端走 /api/mcp/reload 全量重建。
    if shared._mcp:
        try:
            shared._mcp.sync_configs(data)
        except Exception:
            log.exception("mcp sync_configs after PUT failed (file is written)")
    return {"ok": True}


@router.post("/api/mcp/test")
async def test_mcp_endpoint(body: dict) -> dict:
    """向导「测试连接」的真试连（P1，mcp-server-ui-design §4.4）：对未保存
    的 draft entry 建立一次性连接（initialize + tools/list 即拆），不落盘、
    不碰 registry。HTTP 200 恒定，ok:false 带 provider 原始错误全文——
    接口错误永远亮给前端（2026-10-27 决策）。"""
    from ..mcp.registry import probe_mcp_entry

    entry = (body or {}).get("entry")
    if not isinstance(entry, dict) or not entry:
        return {"ok": False, "error": "body must carry {entry: {...}}"}
    to = body.get("timeout")
    try:
        result = await probe_mcp_entry(entry, float(to) if to else None)
    except Exception as e:  # noqa: BLE001 — probe 内部已兜，这里防签名外事故
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return result


@router.post("/api/mcp/reload")
async def reload_mcp_endpoint() -> dict:
    if shared._mcp:
        await shared._mcp.close_all()
    shared._mcp = MCPRegistry()
    shared._mcp.load()
    await shared._mcp.connect_all()
    return {"ok": True, "servers": list(shared._mcp.ensure_loaded().keys())}


@router.post("/api/mcp/reconnect")
async def reconnect_mcp_endpoint(server: str | None = None) -> dict:
    """重试未连上的服务器，不动已连接的（连接是幂等的：只补 pending）。

    与 reload 的区别：reload 重建整个 registry（会断开在用连接、让会话里
    缓存的工具包装器全部失效）；reconnect 只补缺口，适合设置页的重试按钮。

    可选 ``?server=<name>`` 只重试指定服务器（设置页的行级重试按钮）：
    同样不重建 registry、保持冷却簿记语义；对已连接/已禁用的名字是幂等
    no-op，未配置的名字返回 ok:false。
    """
    if not shared._mcp:
        return {"ok": True, "status": []}
    only = None
    if server is not None:
        if server not in shared._mcp.ensure_loaded():
            return {"ok": False, "error": f"unknown mcp server: {server}"}
        only = {server}
    await shared._mcp.connect_all(only=only)
    return {"ok": True, "status": shared._mcp.status()}


def _oauth_target(server: object) -> tuple[dict, object] | None:
    """Validate an OAuth request body → (error response, server config)."""
    from ..mcp import oauth as mcp_oauth

    if not shared._mcp or not isinstance(server, str) or not server:
        return {"ok": False, "error": "body must carry {server: <name>}"}, None
    cfg = shared._mcp.ensure_loaded().get(server)
    if cfg is None or not mcp_oauth.is_oauth(cfg):
        return {"ok": False, "error": f"unknown OAuth server: {server}"}, None
    return None, cfg


@router.post("/api/mcp/oauth/start")
async def mcp_oauth_start(body: dict) -> dict:
    """开始交互式授权（后台任务，立即返回）。授权链接经 GET /api/mcp 的
    status[].oauth.authUrl 下发，由前端打开；结果同样经 oauth.state 收敛。"""
    from ..mcp import oauth as mcp_oauth

    reg = shared._mcp
    error, cfg = _oauth_target((body or {}).get("server"))
    name = (body or {}).get("server")
    if error is not None or cfg is None:
        return error
    if not cfg.enabled:
        return {"ok": False, "error": "enable the server before authorizing"}
    if reg is None:
        return {"ok": False, "error": "MCP registry is not running"}

    async def reconnect(server: str) -> None:
        await reg.connect_all(only={server})

    return mcp_oauth.start(name, cfg, reconnect=reconnect)


@router.post("/api/mcp/oauth/callback")
async def mcp_oauth_callback(body: dict) -> dict:
    """粘贴回跳链接（浏览器无法回到本机回调时的兜底）：只取 code 与 state。"""
    from ..mcp import oauth as mcp_oauth

    name = (body or {}).get("server")
    error, cfg = _oauth_target(name)
    if error is not None or cfg is None:
        return error
    if mcp_oauth.complete(name, (body or {}).get("url")):
        return {"ok": True}
    return {"ok": False, "error": "no authorization is waiting for this link"}


@router.post("/api/mcp/oauth/reset")
async def mcp_oauth_reset(body: dict) -> dict:
    """忘记已保存的令牌与客户端登记；已建立的连接随下次重连失效。"""
    from ..mcp import oauth as mcp_oauth

    name = (body or {}).get("server")
    error, cfg = _oauth_target(name)
    if error is not None or cfg is None:
        return error
    mcp_oauth.clear_tokens(name)
    return {"ok": True, "oauth": mcp_oauth.describe(name, cfg)}
