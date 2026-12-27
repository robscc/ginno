"""Model-config / provider endpoints (split out of api/config.py).

Routes register on the shared router from :mod:`api.config_router`; every name
is re-exported from :mod:`api.config`.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import agents as agents_reg
from .. import paths
from .. import providers as prov_mod
from .. import server_shared as shared
from .. import settings_store
from ..api import env_settings as env_settings_api
from ..lang import t
from ..model_history import model_endpoint
from ..model_tags import codex_efforts, inherit_model_effort, resolve_model_effort
from ..reasoning_mode import session_mode, supports_persistent
from ..service_tier import model_service_tiers, normalize_session_tier
from ..server_shared import _SESSIONS, _push_global_event

from .config_router import router

# Same logger name as the pre-split module (ginno_runtime.api.config).
log = logging.getLogger("ginno_runtime.api.config")

# ---- model configs (Settings → 模型 API, v2) ----


def _agent_lookup(agent_id: str | None):
    return agents_reg.get_agent(agent_id) if agent_id else None


def _read_settings_file() -> dict:
    """宽容读（缺省/损坏 → {}）：消费型路径沿用；写路径必须走 settings_store。"""
    return settings_store.read_settings()


@router.get("/api/model_configs")
def get_model_configs() -> dict:
    settings = _read_settings_file()
    configs = prov_mod.load_configs(settings)
    # SEC-01: masked on read; PUT/verify/list_models unmask before using them.
    for c in configs:
        if c.get("api_key"):
            c["api_key"] = prov_mod.mask_secret(c["api_key"])
    return {
        "configs": configs,
        "default_config": prov_mod.get_default_config(settings),
    }


class PutModelConfigsRequest(BaseModel):
    configs: list
    default_config: str | None = None


def _config_references(config_id: str) -> dict:
    """Who still points at a config: agents (by provider id OR by a per-type
    sub-agent model binding) + default flag.

    子代理绑定也要算(2026-10-23):只探 ``agent.provider`` 会漏掉
    ``subagent_models[type].provider``,配置被删后那些绑定变成悬空引用,
    spawn 子代理时才炸。命中子代理绑定时点名是哪几个类型——否则用户翻
    agent 的 provider 下拉找不到这个配置,等于没说清原因。
    """
    settings = _read_settings_file()
    current_default = settings.get("default_config") or settings.get("default_provider")
    agent_refs: list[dict] = []
    for a in agents_reg.list_agents():
        subs = [
            type_name
            for type_name, binding in (getattr(a, "subagent_models", None) or {}).items()
            if (binding or {}).get("provider") == config_id
        ]
        if a.provider != config_id and not subs:
            continue
        ref = {"id": a.id, "name": a.name}
        if subs:
            ref["subagents"] = subs
        agent_refs.append(ref)
    return {
        "agents": agent_refs,
        "is_default": current_default == config_id,
    }


def _guard_config_removal(stored_ids: set[str], new_ids: set[str], new_default: str | None) -> None:
    """Deletion guard (decision: 删除被引用配置 → 400 带引用清单).

    A config that disappears in a full-array PUT may not be referenced by any
    agent, nor be the current default unless the request also moves the
    default elsewhere.
    """
    blocked: dict[str, dict] = {}
    for rid in sorted(stored_ids - new_ids):
        refs = _config_references(rid)
        if refs["agents"] or (refs["is_default"] and not new_default):
            blocked[rid] = refs
    if blocked:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "The following configs are still referenced and cannot be deleted: "
                + ", ".join(blocked.keys()),
                "references": blocked,
            },
        )
    return None


@router.put("/api/model_configs")
async def put_model_configs(req: PutModelConfigsRequest):
    stored = {c["id"]: c for c in prov_mod.load_configs()}
    # SEC-01: the UI edits a masked config; restore masked api_keys from the
    # stored copy before validation/save. 掩码 = 「未修改」占位（2026-10-29
    # review 定稿）：能还原就还原；还原不了（id 不在存储里，如复制配置换
    # 了 id）置空忽略，绝不把 •••• 落盘、不报错打断保存。
    raw_cfgs = []
    for c in req.configs:
        if isinstance(c, dict):
            prev = stored.get(str(c.get("id") or "").strip()) or {}
            c = {"model_tags": prev.get("model_tags", {}), **c}
        else:
            return JSONResponse(
                status_code=400, content={"ok": False, "error": "Each config must be an object"},
            )
        if prov_mod.is_masked(c.get("api_key")):
            if not prev.get("api_key"):
                log.warning(
                    "model_configs_put_mask_placeholder_ignored id=%s", c.get("id")
                )
            c["api_key"] = prev.get("api_key") or ""
        raw_cfgs.append(c)
    try:
        normalized = prov_mod.validate_configs(raw_cfgs)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(e)})
    new_ids = {c["id"] for c in normalized}
    default = req.default_config
    if default is not None and default not in new_ids:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"default_config {default!r} is not in configs"},
        )
    if default is not None and any(
        c["id"] == default and c.get("kind") == "asr" for c in normalized
    ):
        # 语音识别配置不能当对话默认（不进 load_providers/默认链，绑了必坏）
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"default_config {default!r} is an asr config"},
        )
    blocked = _guard_config_removal(
        {c["id"] for c in prov_mod.load_configs()}, new_ids, default
    )
    if isinstance(blocked, JSONResponse):
        return blocked
    saved = prov_mod.save_configs(normalized, default)
    await _apply_model_config_changes(stored)
    return {
        "ok": True,
        "configs": [
            {**c, "api_key": prov_mod.mask_secret(c.get("api_key"))} for c in saved
        ],
        "default_config": prov_mod.get_default_config(),
    }


@router.post("/api/model_configs/verify")
async def verify_model_config_endpoint(cfg: dict) -> dict:
    """Verify a config DRAFT; on success (decision Q4) the draft is saved
    immediately (upsert by id, ``verified_at`` stamped) and returned. On
    failure nothing is written and ``{ok: false, error}`` comes back with 200
    so the UI can show the yellow banner."""
    # SEC-01: the draft arrives with a masked key ("••••1234") when the user
    # edits an existing config. Resolve it ONCE and use the resolved draft for
    # both the probe and the save — the probe used to get the resolved copy
    # while the save wrote the raw one, so every Settings save of an existing
    # config persisted the mask over the real key (2026-10-24: 智谱 key became
    # "••••OrgQ"; the next request died inside httpx header encoding with a bare
    # UnicodeEncodeError). A mask that cannot be resolved (new/corrupted entry)
    # must be refused, never stored.
    draft = prov_mod.unmask_config_draft(cfg)
    if prov_mod.is_masked(draft.get("api_key")):
        return {
            "ok": False,
            "error": t(
                "The API key is still a mask placeholder — re-enter the real key",
                "API Key 仍是掩码占位值，请重新填写真实 Key",
            ),
        }
    from .. import voice_asr

    normalized = prov_mod.normalize_config(draft)
    if normalized["kind"] == "asr" and voice_asr.MODEL in normalized["models"]:
        if not voice_asr.endpoint(normalized):
            return {"ok": False, "error": t(
                "Enter a supported HTTPS workspace or gateway URL and an API key.",
                "请输入受支持的工作空间或网关 HTTPS 地址及 API Key。",
            )}
        result = await voice_asr.verify(normalized)
    else:
        result = await asyncio.to_thread(prov_mod.verify_config_draft, draft)
    if not result.get("ok"):
        return {
            "ok": False,
            "error": result.get("error"),
            "latency_ms": result.get("latency_ms"),
        }
    stored = {c["id"]: c for c in prov_mod.load_configs()}
    config_id = str(draft.get("id") or "").strip() or f"prov_{uuid.uuid4().hex[:8]}"
    previous = stored.get(config_id) or {}
    saved_cfg = prov_mod.normalize_config({"model_tags": previous.get("model_tags", {}), **draft})
    saved_cfg["verified_at"] = int(time.time())
    saved_cfg["last_error"] = None
    saved_cfg["id"] = config_id
    merged = {**stored, config_id: saved_cfg}
    try:
        saved = prov_mod.save_configs(list(merged.values()))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    saved_cfg = next(c for c in saved if c["id"] == config_id)
    await _apply_model_config_changes(stored)
    return {
        "ok": True,
        "config": {**saved_cfg, "api_key": prov_mod.mask_secret(saved_cfg.get("api_key"))},
        "latency_ms": result.get("latency_ms"),
    }


@router.post("/api/model_configs/list_models")
def list_model_config_models(cfg: dict) -> dict:
    """Fetch a config DRAFT's model catalogue from its provider (「从 API 拉取
    模型」). Nothing is saved — id not required. Sync so the network round-trip
    runs in the threadpool; HTTP 200 always, ok:false carries the error, same
    convention as the verify endpoint."""
    # SEC-01 同 verify 端点：草稿带着掩码 key 且反掩码失败（新配置/复制配置
    # 无存量 id 可解析）时必须拒绝——掩码 4 个 bullet 是非 ASCII，放进
    # x-api-key header 会在 httpx ASCII 编码处炸 UnicodeEncodeError 天书
    # （2026-10-29 真机：拉取模型列表报 'ascii' codec can't encode
    # characters in position 0-3，正是 MASK_PREFIX 的 4 个 •）。
    draft = prov_mod.unmask_config_draft(cfg)
    if prov_mod.is_masked(draft.get("api_key")):
        return {
            "ok": False,
            "error": t(
                "The API key is still a mask placeholder — re-enter the real key",
                "API Key 仍是掩码占位值，请重新填写真实 Key",
            ),
        }
    return prov_mod.list_models_draft(draft)


@router.delete("/api/model_configs/{config_id}")
async def delete_model_config(config_id: str):
    stored = {c["id"]: c for c in prov_mod.load_configs()}
    if config_id not in stored:
        return JSONResponse(
            status_code=404, content={"ok": False, "error": f"unknown config: {config_id}"}
        )
    refs = _config_references(config_id)
    if refs["agents"] or refs["is_default"]:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": f"Config {config_id} is still referenced and cannot be deleted",
                # same shape as the PUT removal guard: keyed by config id
                "references": {config_id: refs},
            },
        )
    remaining = [c for c in stored.values() if c["id"] != config_id]
    settings = _read_settings_file()
    was_default = (settings.get("default_config") or settings.get("default_provider")) == config_id
    new_default = None
    if was_default:
        # design §2.5: default moves to the first enabled config (or clears to
        # "" so the legacy default_provider fallback takes over); asr 卡不能
        # 当对话默认（load_providers/默认链都跳过它，绑了必坏）
        new_default = next(
            (c["id"] for c in remaining
             if c.get("enabled") and c.get("kind") != "asr"),
            "",
        )
    prov_mod.save_configs(remaining, new_default)
    await _apply_model_config_changes(stored)
    return {"ok": True, "default_config": prov_mod.get_default_config()}


# ---- providers (Settings → 模型 API, legacy read-only-compat view) ----


def _config_to_legacy(cfg: dict) -> dict:
    """Project a v2 config into the legacy slot-dict shape the pre-v2
    frontend reads: no ``id`` key (the dict key IS the id), and the custom
    slot keeps its historical ``model`` field name alongside ``default_model``."""
    out = {k: v for k, v in cfg.items() if k != "id"}
    out["default_model"] = cfg.get("default_model") or ""
    out.setdefault("model", out["default_model"])
    return out


@router.get("/api/providers")
def get_providers() -> dict:
    settings = _read_settings_file()
    configs = prov_mod.load_configs(settings)
    # kind="asr" 卡不进 legacy providers 视图——聊天侧（模型选择、agents
    # 下拉、会话绑定）全部经此读取；asr 卡按 id 供 ginno_runtime.asr 调用。
    legacy = {cfg["id"]: _config_to_legacy(cfg) for cfg in configs
              if cfg.get("kind") != "asr"}
    # SEC-01: same rule as GET /api/settings — keys never leave the process in
    # plaintext. PUT /api/providers restores masked ones from storage.
    for c in legacy.values():
        models = [*(c.get("models") or []), c["default_model"]]
        efforts = {
            model: levels for model in models
            if (levels := codex_efforts(c, model)) is not None
        }
        if efforts:
            c["model_thinking_efforts"] = efforts
        modes = {m: ["standard", "persistent"] for m in models if supports_persistent(c, m)}
        if modes:
            c["model_reasoning_modes"] = modes
        tiers = {model: levels for model in models if (levels := model_service_tiers(c, model))}
        if tiers:
            c["model_service_tiers"] = tiers
        if c.get("api_key"):
            c["api_key"] = prov_mod.mask_secret(c["api_key"])
    return {
        "default_provider": prov_mod.get_default_config(settings),
        "providers": legacy,
    }


class PutProvidersRequest(BaseModel):
    providers: dict
    default_provider: str | None = None


def _refresh_session_metas(previous: dict[str, dict] | None = None) -> dict[str, dict]:
    """Re-resolve every session meta's provider/model against current config.

    Session metas persist provider/model from creation time; the topbar label
    and rebuilt graphs (``_ensure_session``) read them, so after a provider
    config change — or on startup, to heal metas frozen by older builds — they
    must be re-resolved. A session's own still-resolvable binding — the model
    picked at creation or switched via the chat model chip — is PRESERVED;
    only bindings that no longer resolve (provider disabled/deleted, model
    dropped from its list) fall back to the enabled agent provider, else the
    enabled global default.
    """
    from ..agents.registry import provider_is_deliberate
    from ..session_meta import _session_meta_update_all

    settings = _read_settings_file()
    providers = prov_mod.load_providers(settings)
    default_pid = prov_mod.get_default_provider(settings)
    refreshed = {}

    def enabled(pid: str | None) -> bool:
        return bool((providers.get(pid) or {}).get("enabled"))

    def allows(pid: str | None, model: str | None) -> bool:
        allowed = (providers.get(pid) or {}).get("models") or []
        return bool(model) and (not allowed or model in allowed)

    def refresh_binding(m: dict) -> dict:
        cur_pid = m.get("provider")
        cur_model = m.get("model")
        provider, model = cur_pid, cur_model
        if not enabled(cur_pid) or not allows(cur_pid, cur_model):
            ag = _agent_lookup(m.get("agent_id"))
            agent_pid = ag.provider if provider_is_deliberate(ag) else None
            provider = agent_pid if enabled(agent_pid) else default_pid
            agent_model = ag.model if ag and allows(provider, ag.model) else None
            model = agent_model or prov_mod.model_for_provider(providers, provider)

        saved_effort = m.get("thinking_effort")
        target_cfg = providers.get(provider)
        if previous is None and (provider, model) == (cur_pid, cur_model):
            eff = resolve_model_effort(target_cfg, model, saved_effort)
        else:
            source_cfg = (previous if previous is not None else providers).get(cur_pid)
            eff = inherit_model_effort(source_cfg, cur_model, target_cfg, model, saved_effort)
        effort = eff or "auto"
        binding_changed = (provider, model) != (cur_pid, cur_model)
        prev_cfg = (previous or {}).get(cur_pid)
        connection_changed = prev_cfg is not None and (
            prev_cfg.get("protocol") != (target_cfg or {}).get("protocol")
            or model_endpoint(prev_cfg) != model_endpoint(target_cfg or {})
        )
        tier = ("follow" if binding_changed or connection_changed
                else normalize_session_tier(m, target_cfg, model))
        mode = "standard" if binding_changed or connection_changed else session_mode(m, target_cfg, model)
        mode_changed = m.get("reasoning_mode", "standard") != mode
        tier_changed = m.get("service_tier", "follow") != tier
        effort_changed = saved_effort is not None and effort != saved_effort
        if m.get("id") in _SESSIONS:
            refreshed[m["id"]] = {
                "provider": provider, "model": model, "thinking_effort": effort,
                "reasoning_mode": mode, "mode_changed": mode_changed,
                "binding_changed": binding_changed, "effort_changed": effort_changed,
                "service_tier": tier, "tier_changed": tier_changed,
                "effort_reset": effort_changed and effort == "auto",
            }
        if binding_changed or effort_changed or tier_changed or mode_changed:
            return {"provider": provider, "model": model, "thinking_effort": effort, "service_tier": tier,
                    "reasoning_mode": mode}
        return {}

    projects_root = paths.home() / "projects"
    if projects_root.is_dir():
        for slug_dir in sorted(projects_root.iterdir()):
            if slug_dir.is_dir():
                _session_meta_update_all(slug_dir.name, refresh_binding)
    return refreshed


async def _apply_model_config_changes(previous: dict[str, dict]) -> None:
    from .sessions._base import build_model

    bindings = _refresh_session_metas(previous)
    events = []
    for sid, session in list(_SESSIONS.items()):
        binding = bindings.get(sid)
        if not binding or (sid not in shared._RUNNING_TURNS and not shared._SESSION_WS.get(sid)):
            _SESSIONS.pop(sid, None)
            continue
        provider, model = binding["provider"], binding["model"]
        effort = binding["thinking_effort"]
        try:
            built = build_model(
                provider, model, session_id=sid,
                thinking_effort=None if effort == "auto" else effort,
            )
        except ValueError as e:
            log.warning("session config refresh failed session=%s: %s", sid, e)
            _SESSIONS.pop(sid, None)
            continue
        # Keep the registered entry for the running turn and connected clients.
        # A model call already in flight keeps the client it acquired earlier.
        session.update(model=built, model_provider=provider, model_name=model,
                       thinking_effort=effort, reasoning_mode=binding["reasoning_mode"], service_tier=binding["service_tier"])
        if binding["binding_changed"] or binding["effort_changed"] or binding["tier_changed"] or binding["mode_changed"]:
            events.append((sid, {
                "session_id": sid, "provider": provider, "model": model,
                "thinking_effort": effort, "service_tier": binding["service_tier"], "effective": "next_step",
                "reasoning_mode": binding["reasoning_mode"],
                "effort_reset": binding["effort_reset"],
            }))
    await _push_global_event("providers.changed", {})
    for sid, data in events:
        await shared._push_session_event(sid, "session.model_changed", data)


@router.put("/api/providers")
async def put_providers(req: PutProvidersRequest) -> dict:
    # Forward to the v2 store: the dict payload is converted to configs and
    # merged by id (configs not expressible in the legacy dict form survive);
    # the default is written to the NEW key only (default_config).
    # SEC-01: the payload round-trips what GET /api/providers handed out, i.e.
    # masked keys — resolve them against storage before saving, exactly like
    # PUT /api/model_configs does.
    stored = {c["id"]: c for c in prov_mod.load_configs()}
    providers: dict = {}
    for pid, cfg in (req.providers or {}).items():
        cfg = dict(cfg or {})
        cfg.setdefault("model_tags", (stored.get(pid) or {}).get("model_tags", {}))
        if prov_mod.is_masked(cfg.get("api_key")):
            prev_key = (stored.get(pid) or {}).get("api_key")
            if not prev_key:
                # 同 PUT /api/model_configs：掩码=未修改占位，置空忽略
                log.warning("providers_put_mask_placeholder_ignored id=%s", pid)
                prev_key = ""
            cfg["api_key"] = prev_key
        providers[pid] = cfg
    saved = prov_mod.save_providers(providers)
    default = req.default_provider
    if default:
        # 读-改-写走统一存储层（锁 + 原子写 + 损坏拒写），不再直接
        # write_text 整文件覆盖。
        def _set_default(doc: dict) -> dict:
            doc["default_config"] = default
            return doc

        try:
            settings_store.update(_set_default)
        except settings_store.SettingsCorruptError as e:
            return env_settings_api.corrupt_response(e)
        except settings_store.SettingsWriteError as e:
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": "write_failed", "detail": str(e)},
            )
    else:
        default = prov_mod.get_default_provider()
    await _apply_model_config_changes(stored)
    # Same SEC-01 outbound rule as GET: the echo carries no plaintext keys.
    echo = {pid: {**cfg, "api_key": prov_mod.mask_secret(cfg.get("api_key"))}
            for pid, cfg in saved.items()}
    return {"ok": True, "providers": echo, "default_provider": default}


@router.post("/api/providers/{provider_id}/verify")
async def verify_provider(provider_id: str) -> dict:
    return await asyncio.to_thread(prov_mod.verify, provider_id)


@router.post("/api/providers/{provider_id}/search_probe")
def provider_search_probe(provider_id: str) -> dict:
    """User-triggered (the 测试联网 button) probe of the model's built-in web
    search. Sync so the network round-trip runs in the threadpool, not on the
    event loop."""
    from .. import providers as _prov

    return _prov.search_probe(provider_id)
