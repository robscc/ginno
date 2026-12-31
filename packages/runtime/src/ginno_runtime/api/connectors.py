"""Connector endpoints (connector-module-design.md §5).

- GET  /api/connectors            — list + aggregate dot
- GET  /api/connectors/{id}       — one connector (status + config + install steps)
- PATCH /api/connectors/{id}/config — set_config (schema-checked, lenient)
- POST /api/connectors/{id}/action — module actions: reveal_folder /
  browser_handoff_release / confirm_domain / profile_start / profile_stop
"""

from __future__ import annotations

import subprocess
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .. import paths
from ..connectors import ensure_builtin_connectors
from ..connectors import registry as conn_registry
from ..lang import t

router = APIRouter()


@router.on_event("startup")
async def _seed() -> None:
    ensure_builtin_connectors()


# ---- 扩展轨 relay(设计 §3):扩展经 /extension(/v2 别名)连入 -------------

@router.websocket("/extension")
@router.websocket("/extension/v2")
async def extension_relay(ws: WebSocket) -> None:
    from ..browser.relay import extension_endpoint

    await extension_endpoint(ws)


# ---- 连接器事件通道(connector §5 的推送半边;轮询自此降级为兜底) ------

@router.websocket("/api/ws/connectors")
async def connectors_events_ws(ws: WebSocket) -> None:
    import asyncio

    from ..connectors.events import connector_events, wire_default_producers

    ensure_builtin_connectors()
    wire_default_producers()
    await ws.accept()
    ev_bus = connector_events()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def _listener(type_: str, data: dict) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, {"type": type_, **data})

    ev_bus.subscribe(_listener)
    try:
        # snapshot first: list + latest pushed page + latest progress
        reg = conn_registry()
        await ws.send_json({
            "type": "snapshot",
            "connectors": reg.list_payload(),
            "latestPage": ev_bus.latest_page,
            "latestProgress": ev_bus.latest_progress,
        })
        from .event_socket import forward_events

        await forward_events(ws, queue)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 — client vanished mid-send
        pass
    finally:
        ev_bus.unsubscribe(_listener)


@router.get("/api/connectors/browser/pushed-page")
async def pushed_page() -> dict:
    from ..connectors.events import connector_events, wire_default_producers

    wire_default_producers()
    return {"page": connector_events().latest_page}


def _mods_runtime_block() -> dict:
    """页面顶部健康条的数据(设计 §6):Node / broker / mods 加载数。

    全部字段独立 best-effort:取不到给 null,绝不因为 mods 环境缺失让列表 500。
    """
    runtime: dict = {
        "nodePath": None,
        "brokerOk": None,
        "modsEnabled": None,
        "loadedCount": None,
        # 通道状态机(disabled|connecting|connected|reconnecting|unavailable)
        # ——前端据此区分「正在连」和「真的不可用」,别把握手期报成故障。
        "status": None,
        "detail": "",
    }
    try:
        from ..mods.bridge_utils import load_mods_settings, resolve_node

        runtime["nodePath"] = resolve_node()
        runtime["modsEnabled"] = bool(load_mods_settings().get("enabled", True))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..mods.channel import get_channel

        channel = get_channel()
        runtime["brokerOk"] = bool(getattr(channel, "is_connected", False))
        avail = channel.availability()
        runtime["status"] = avail.get("status")
        runtime["detail"] = avail.get("detail") or ""
        runtime["loadedCount"] = sum(
            1 for state in (getattr(channel, "mods_state", None) or {}).values()
            if str((state or {}).get("status") or "") == "loaded"
        )
    except Exception:  # noqa: BLE001
        pass
    return runtime


def _dot_inputs() -> dict:
    # Keep process probes and settings I/O off the WebSocket event loop.
    from .. import vibe_island
    from ..mods.bridge_utils import load_mods_settings

    vibe_island.report_status(force=True)
    return load_mods_settings()["items"]


@router.get("/api/connectors/status/dot")
async def connector_dot() -> dict:
    import asyncio

    from ..connectors.mod_adapter import live_mod_statuses

    items = await asyncio.to_thread(_dot_inputs)
    return {"aggregateDot": conn_registry().aggregate_dot(mod_statuses=live_mod_statuses(items))}


@router.get("/api/connectors")
async def list_connectors() -> dict:
    # ensure_builtin_connectors 内部同步 mod 动态实例(设计 S1),因此列表里
    # 始终同时包含内置连接器与已安装 mod。
    ensure_builtin_connectors()
    reg = conn_registry()
    payload = reg.list_payload()
    payload["runtime"] = _mods_runtime_block()
    return payload


@router.get("/api/a2a/peers")
async def list_a2a_peers() -> dict:
    """已接入的 A2A 远端对端列表（remote-session-design.md R2/R3）。

    供新建对话的执行方选择器与 @ 菜单列出远端 peer。**脱敏**：绝不回 token
    明文（用既有 to_public 口径），只给选择器需要的展示与路由字段。
    """
    from ..a2a.peers import PeerStore

    try:
        records = PeerStore().list_all()
    except Exception:  # noqa: BLE001 — 读失败给空列表，不让选择器崩
        return {"ok": True, "peers": []}
    reg = conn_registry()
    out = []
    for r in records:
        # 连接状态来自 registry 同步/探针上报(hub 详情「对端节点」页签消费);
        # 未注册实例(尚未 sync)给空串,前端按「未知」降级。
        snap: dict = {}
        try:
            if reg.get(r.id) is not None:
                snap = reg.status_of(r.id)
        except Exception:  # noqa: BLE001 — 状态读取失败不拖垮清单
            snap = {}
        out.append({
            "slug": r.slug,
            "id": r.id,
            "name": r.name or r.slug,
            "endpoint": r.endpoint,
            "enabled": bool(r.enabled),
            "trust": r.trust,
            "caps": list(r.caps or []),
            "status": str(snap.get("status") or ""),
            "statusDetail": str(snap.get("statusDetail") or ""),
        })
    return {"ok": True, "peers": out}


@router.get("/api/connectors/{cid}")
async def connector_detail(cid: str) -> Any:
    ensure_builtin_connectors()  # 幂等:先同步 mod 集合,再解析 id
    reg = conn_registry()
    conn = reg.get(cid)
    if conn is None:
        return JSONResponse({"ok": False, "error": f"unknown connector: {cid}"}, status_code=404)
    payload = reg.status_of(cid)
    defaults = conn.default_config()
    try:
        stored = conn.read_stored_config()
    except Exception:  # noqa: BLE001 — 详情页降级为空覆盖
        stored = {}
    # 设计 §3.2:config = 用户覆盖;effective = defaults ∪ stored。
    payload["config"] = stored
    payload["overrides"] = stored  # 兼容别名
    payload["defaults"] = defaults
    payload["effective"] = reg.read_config(cid)
    payload["configSchema"] = conn.config_schema()
    payload["installSteps"] = conn.install_steps()
    payload["detailView"] = conn.detail_view()
    if conn.kind == "mod":
        # S3 只读暴露现有 classic grant;写回仍走 PUT /api/mods。
        grant_fn = getattr(conn, "classic_grant", None)
        payload["classicGrant"] = grant_fn() if callable(grant_fn) else "ask"
    return payload


@router.patch("/api/connectors/{cid}/config")
async def update_connector_config(cid: str, body: dict) -> Any:
    ensure_builtin_connectors()
    reg = conn_registry()
    conn = reg.get(cid)
    if conn is None:
        return JSONResponse({"ok": False, "error": f"unknown connector: {cid}"}, status_code=404)
    if not isinstance(body, dict) or not body:
        return JSONResponse({"ok": False, "error": "body must be a non-empty object"}, status_code=400)
    schema = conn.config_schema()
    props = (schema or {}).get("properties") or {}
    # enabled 是底座级开关(卡片/抽屉的启停按钮走这条 PATCH),对所有 kind
    # 合法;mod 适配器会把它写回 settings.mods.items.<name>.enabled。
    allowed = set(props) | {"enabled"}
    # mod 的动态键:默认值 / 已存覆盖里的键同样合法(设计 §8-2);真正未知的
    # 键仍拒绝,避免拼写错误静默落盘。
    if getattr(conn, "kind", "builtin") == "mod":
        try:
            allowed |= set(conn.default_config() or {})
            allowed |= set(conn.read_stored_config() or {})
        except Exception:  # noqa: BLE001 — 读失败时退回 schema 白名单
            pass
    unknown = [k for k in body if k not in allowed and k != "confirmed_domains"]
    if unknown:
        return JSONResponse(
            {"ok": False, "error": f"unknown config keys: {', '.join(unknown)}"}, status_code=400)
    clean = {k: v for k, v in body.items() if k in allowed}
    reg.write_config(cid, clean)
    applied: Any = None
    try:
        result = await conn.apply_config(reg.read_config(cid))
        applied = result if isinstance(result, dict) else {
            "ok": True, "reloaded": True, "error": None,
        }
    except Exception as e:  # noqa: BLE001 — apply hooks are best-effort
        applied = {"ok": False, "reloaded": False,
                   "error": f"{type(e).__name__}: {e}"}
    if getattr(conn, "kind", "builtin") == "mod":
        # 配置(以及随之重载的 runner 状态)变化后刷新动态实例。
        try:
            from ..connectors.mod_adapter import sync_mod_connectors

            sync_mod_connectors(reg)
        except Exception:  # noqa: BLE001 — 同步失败不影响保存结果
            pass
    return {"ok": True, "config": conn.read_stored_config(), "applied": applied}


@router.post("/api/connectors/wecom-bot/test")
async def wecom_test_connection(body: dict) -> dict:
    """一次性凭证测试（仿 MCP test 的语义）：建连 → 订阅 → 立即断开。

    不碰 registry、不占长连接位；HTTP 恒 200，``ok:false`` 携带原始错误
    全文（凭证错误 / 网络问题可区分）。
    """
    from ..channels.wecom.client import probe_credentials

    ensure_builtin_connectors()
    reg = conn_registry()
    stored = reg.read_config("wecom-bot")
    bot_id = str((body or {}).get("bot_id") or stored.get("bot_id") or "").strip()
    secret = str((body or {}).get("secret") or stored.get("secret") or "").strip()
    if not (bot_id and secret):
        return {"ok": False, "error": "bot_id and secret are required"}
    try:
        await probe_credentials(bot_id, secret)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001 — 测试端点永远 200，错误走 ok:false
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@router.post("/api/connectors/{cid}/action")
async def connector_action(cid: str, body: dict) -> Any:
    ensure_builtin_connectors()
    reg = conn_registry()
    action = (body or {}).get("action", "")
    if action == "reveal_folder":
        target = paths.home() / (body.get("folder") or "browser-extension")
        try:
            target.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["open", "-R", str(target)])
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
    if action == "browser_return_control":
        from ..tools.browser_tools import return_control

        return {"ok": return_control(body.get("sessionId"), body.get("tabId"))}
    if action == "browser_handoff_release":
        from ..tools.browser_tools import release_handoff

        ok = release_handoff(body.get("tabId", cid))
        return {"ok": bool(ok)}
    if action == "confirm_domain":
        # 受保护域名确认(设计 §6):加入 chrome-extension 的 confirmed_domains
        domain = (body.get("domain") or "").strip().lower()
        if not domain:
            return JSONResponse({"ok": False, "error": "domain required"}, status_code=400)
        reg.write_config("chrome-extension", {})  # ensure section exists
        from .. import settings_store

        def _mut(settings: dict) -> dict | None:
            conns = settings.setdefault("connectors", {})
            ce = conns.setdefault("chrome-extension", {})
            confirmed = ce.setdefault("confirmed_domains", [])
            if domain in confirmed:
                return None
            confirmed.append(domain)
            return settings

        try:
            settings_store.update(_mut)
        except settings_store.SettingsCorruptError:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "error": "settings_corrupt",
                         "detail": "settings.json is corrupt; write refused"},
            )
        return {"ok": True, "confirmedDomains": reg.read_config("chrome-extension").get("confirmed_domains", [])}
    if action == "profile_start":
        from ..browser.executor import get_profile_backend

        b = get_profile_backend()
        try:
            await b.ensure_running()
            reg.report("browser-profile", "connected", "Running")
            return {"ok": True, "tabs": await b.tabs_context()}
        except Exception as e:  # noqa: BLE001
            reg.report("browser-profile", "error", str(e))
            return {"ok": False, "error": str(e)}
    if action == "profile_stop":
        from ..browser.executor import get_profile_backend

        b = get_profile_backend()
        await b.shutdown()
        reg.report("browser-profile", "disconnected", "Stopped")
        return {"ok": True}
    if action == "extension_status_refresh":
        from ..browser.relay import relay_state

        return {"ok": True, "relay": relay_state().snapshot()}
    if action == "a2a_preview_card":
        # A2A 接入向导第 2 步 Card 预览（a2a-connector-design.md §6.1）。
        # 实现体在 connectors/a2a.py（枢纽同模块）：SSRF guard + 20s 拉取 +
        # 缺字段清单；异常在彼处压成 ok:false，token 绝不回显。
        from ..connectors.a2a import preview_card as _a2a_preview

        return await _a2a_preview(str((body or {}).get("url") or ""))
    if action == "a2a_add_peer":
        # 接入向导第 4 步：建 PeerRecord + 立即同步动态实例。
        from ..connectors.a2a import add_peer as _a2a_add

        return _a2a_add(body or {})
    if action == "a2a_delete_peer":
        # hub 详情「对端节点」页签的行删除;未终态任务守卫在实现体内
        # (PendingTaskError → ok:false + pending 清单,409 语义)。
        from ..connectors.a2a import delete_peer as _a2a_delete

        return _a2a_delete(body or {})
    if action == "a2a_reconnect_peer":
        # P0 连通探针(fetch_card):结果回 registry 并保留到下次 sync。
        from ..connectors.a2a import reconnect_peer as _a2a_reconnect

        return await _a2a_reconnect(body or {})
    if action == "a2a_reset_inbound_address":
        # 危险操作：轮换入站能力 token（旧地址立即失效），identity 不动，
        # 审计必记（实现体内）。
        from ..connectors.a2a import reset_inbound_address as _a2a_reset

        return _a2a_reset()
    return JSONResponse({"ok": False, "error": f"unknown action: {action}"}, status_code=400)


# ---- browser handoff (设计 M3): tool 阻塞等待接管,UI 查询 + 释放 ----------

@router.get("/api/connectors/browser/handoff")
async def handoff_status() -> dict:
    from ..tools.browser_tools import _handoff_events

    return {"active": [
        {"tabId": k, "since": None} for k in _handoff_events if not k.startswith("embedded:")
    ]}


# ---- MCP-shaped exposure (设计 M3「占协议端点」): POST /mcp ----------------
# Streamable-HTTP-flavoured JSON-RPC: initialize / tools/list / tools/call.
# Third-party harnesses (dsh-style) can drive Ginno's browser channel through
# the same dispatch the internal tools use — extension track preferred.

_MCP_PROTOCOL = "2024-11-05"


def _mcp_tools_payload() -> list[dict]:
    from ..tools.browser_tools import BROWSER_TOOL_NAMES, build_browser_tools

    out = []
    for t in build_browser_tools():
        if t.name not in BROWSER_TOOL_NAMES:
            continue
        try:
            schema = t.args_schema.schema() if hasattr(t.args_schema, "schema") else (t.args or {})
        except Exception:  # noqa: BLE001
            schema = t.args or {}
        out.append({"name": t.name, "description": t.description or "",
                    "inputSchema": schema})
    return out


async def _mcp_call_tool(name: str, args: dict) -> dict:
    from ..browser.cdp import CDPError
    from ..browser.relay import RelayError
    from ..tools.browser_tools import _dispatch

    try:
        if name == "browser_handoff":
            return {"content": [{"type": "text", "text": (
                t("handoff wait is not applicable to external calls; use tools like browser_stop.",
                  "handoff 等待不适用于外部调用;请用 browser_stop 等工具。"))}]}
        res = await _dispatch(name, args)
        if isinstance(res, list):  # already content blocks
            texts = [b.get("text", "") for b in res
                     if isinstance(b, dict) and b.get("type") == "text"]
            images = [b for b in res
                      if isinstance(b, dict) and b.get("type") == "image_url"]
            content = [{"type": "text", "text": "\n".join(t for t in texts if t)}]
            for b in images:
                url = (b.get("image_url") or {}).get("url", "")
                if url.startswith("data:"):
                    mime, _, data = url[5:].partition(";base64,")
                    content.append({"type": "image", "data": data,
                                    "mimeType": mime or "image/jpeg"})
            return {"content": content}
        return {"content": [{"type": "text", "text": str(res)}]}
    except (CDPError, RelayError) as e:
        return {"content": [{"type": "text", "text": f"[error] {e}"}], "isError": True}


@router.post("/mcp")
async def mcp_endpoint(body: dict) -> Any:
    method = body.get("method")
    mid = body.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": _MCP_PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ginno-browser", "version": "1.0.0"},
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid,
                "result": {"tools": _mcp_tools_payload()}}
    if method == "tools/call":
        p = body.get("params") or {}
        result = await _mcp_call_tool(str(p.get("name", "")), p.get("arguments") or {})
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}
