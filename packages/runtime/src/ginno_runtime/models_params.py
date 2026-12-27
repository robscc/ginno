"""Thinking-effort / sampling / provider-parameter helpers for ``build_model``.

Split out of :mod:`ginno_runtime.models`; every name is re-exported there so
existing imports (``from ginno_runtime.models import normalize_effort`` /
``resolve_api_key`` / ``thinking_dialect``) keep working unchanged.
"""

from __future__ import annotations

import os
from typing import Any

from ._version import ginno_user_agent
from .model_tags import LEGACY_EFFORTS, codex_efforts, codex_tag, resolve_model_effort

# ---- 思考强度(thinking-effort-design.md §1/§3)-----------------------------
THINKING_EFFORTS = LEGACY_EFFORTS


# 档位 → token 预算内置默认;provider 配置 thinking_budgets 可整体覆盖。
_THINKING_BUDGETS = {"low": 4096, "medium": 16384, "high": 32768}


def normalize_effort(value: Any) -> str | None:
    """容错解析档位:None/"auto"/空/非法值 → None(= 跟随 provider 配置)。"""
    v = str(value or "").strip().lower()
    return v if v in THINKING_EFFORTS else None


def thinking_budgets(cfg: dict) -> dict[str, int]:
    """档位 → token 预算;provider 配置 thinking_budgets 的正整数覆盖默认。"""
    out = dict(_THINKING_BUDGETS)
    custom = cfg.get("thinking_budgets")
    if isinstance(custom, dict):
        for k in out:
            try:
                n = int(custom.get(k) or 0)
            except (TypeError, ValueError):
                continue
            if n > 0:
                out[k] = n
    return out


def thinking_dialect(cfg: dict, model: str | None) -> str:
    """openai-compat 的思考方言:qwen / zhipu / glm / deepseek / generic
    (按模型名 + base_url 判别;判别不出 → generic 尽力透传 reasoning_effort)。

    路由前缀（2026-11-22 会话 1821ce8 报障实案）：magpie 等网关用
    ``pool/model`` 名（zhipu/glm-5.3、bailian-token-plan-2/qwen3.8-max），
    整串 startswith 会被池名遮蔽误判 generic——取 ``/`` 末段（leaf）判别，
    全名仅作补充命中。zhipu 判定优先于 glm：zhipu 池的 leaf 也是 glm 开头，
    但上游（Zhipu 官方兼容层）吃 reasoning_effort 且值域特有
    （none/minimal/low/medium/high/xhigh/max，1210 报错实证）——旧 thinking
    开关在它那儿只减不关（disabled 实测仍回 19 字思考）。
    """
    m = (model or "").lower()
    # leaf 优先于全名：qwen-token-plan/glm-5.3 的模型是 glm，全名 startswith
    # ("qwen") 会误判（实测踩坑）——只有 leaf 判不出时才看全名。
    leaf = m.rsplit("/", 1)[-1] if "/" in m else m
    base = str(cfg.get("base_url") or "").lower()
    if leaf.startswith(("qwen", "qwq")):
        return "qwen"
    if "dashscope" in base:
        return "qwen"
    if m.startswith("zhipu/") or "zhipu" in base:
        # 仅网关 zhipu 池（模型名 zhipu/ 前缀或 base_url 含 zhipu）——
        # bigmodel 直连端点仍走 glm 老开关（GLM-4.x 系原生参数，存量
        # 契约）；GLM-5 系新值域 reasoning_effort 只在 zhipu 池实测过。
        return "zhipu"
    if leaf.startswith(("glm", "chatglm")) or "bigmodel" in base:
        return "glm"
    if "deepseek" in leaf:
        return "deepseek"
    return "generic"


def _effective_effort(cfg: dict, model: str | None, value: Any) -> str | None:
    """The per-model tag takes precedence over the provider-wide default."""
    if cfg.get("thinking_mode") == "none" and codex_tag(cfg, model) is None:
        return None
    return resolve_model_effort(cfg, model, value)


def _sampling(cfg: dict[str, Any]) -> tuple[float | None, int | None]:
    """Sampling params for the chat constructors (both explicit kwargs).

    max_tokens 语义(2026-10-16,office-bench 根因修复):正值 → int 值;
    0 → None(完全不传,交由端点自决——thinking 模型的 reasoning 计入输出
    预算,一个过小的上限会让重任务在思考阶段耗尽预算、content 一个字不吐);
    缺省(None,只有未 normalize 的调用方)→ 沿用历史默认 8192。
    以显式 ``max_tokens=`` kwarg 传给 ChatX 构造器,不再经 model_kwargs
    (langchain 对后者每次打 UserWarning: should be specified explicitly)。
    """
    temperature = cfg.get("temperature")
    mt = cfg.get("max_tokens")
    max_tokens: int | None
    if mt is None:
        max_tokens = 8192
    elif int(mt) > 0:
        max_tokens = int(mt)
    else:  # 0 → None = 不传,端点自决
        max_tokens = None
    return (float(temperature) if temperature is not None else None, max_tokens)


def server_web_search_on(cfg: dict) -> bool:
    """True when this provider searches the web *itself*, through the
    Anthropic protocol's server-side ``web_search`` tool.

    Gin's own ``web_search`` tool (tools/web_tools.py) scrapes a search engine
    from the machine; that is unreachable on networks that block the public
    engines, and duplicating it makes the model search twice. Gateways that
    implement Anthropic's server tools (corporate model hubs, proxies) run the
    search on their side and return the results inline with the answer, so we
    bind their tool instead and leave ours unbound — see
    graph.build_all_tools.
    """
    return bool(cfg.get("protocol") == "anthropic" and cfg.get("server_web_search"))


# The server-side tool dict, passed through to the API verbatim. langchain-anthropic
# recognises any tool type starting with `web_search_` as builtin (its
# _BUILTIN_TOOL_PREFIXES) and forwards it without conversion, and web_search is GA
# so it needs no beta header. `max_uses` bounds gateway-side search calls per turn.
_SERVER_WEB_SEARCH_TYPE = "web_search_20250305"


def _server_web_search_tool(cfg: dict) -> dict[str, Any]:
    try:
        max_uses = int(cfg.get("server_web_search_max_uses") or 5)
    except (TypeError, ValueError):
        max_uses = 5
    return {
        "type": _SERVER_WEB_SEARCH_TYPE,
        "name": "web_search",
        "max_uses": max(1, min(max_uses, 20)),
    }


def _anthropic_with_server_search(model, cfg: dict):
    """Return *model* with every ``bind_tools`` call carrying the gateway's
    server-side web_search tool.

    The graph binds the per-agent tool allowlist itself
    (graph.agent_node_factory → model.bind_tools(allowed)), so pre-binding here
    would hand back a RunnableBinding with no bind_tools and the allowlist
    would be dropped. Subclassing keeps the normal bind path intact and makes
    the server tool unconditional — it is a model capability, not a tool the
    agent's allowlist can (or should) revoke.
    """
    base = type(model)

    class _WithServerWebSearch(base):
        def bind_tools(self, tools=None, **kwargs):
            merged = list(tools or [])
            if not any(
                isinstance(t, dict)
                and str(t.get("type") or "").startswith("web_search_")
                for t in merged
            ):
                merged.append(_server_web_search_tool(cfg))
            return super().bind_tools(merged, **kwargs)

    # Rebuild the same model as the subclass so pydantic validation still runs
    # (a plain __class__ assignment is rejected by pydantic's __setattr__).
    return _WithServerWebSearch(**cfg_dump_fields(model))


def cfg_dump_fields(model) -> dict[str, Any]:
    """The constructor fields of a pydantic model instance (best effort)."""
    try:
        return {k: getattr(model, k) for k in type(model).model_fields}
    except Exception:
        return {}


def resolve_api_key(raw: Any) -> str:
    """解析 api_key：支持 ``env:VAR`` 引用，让密钥不必落进可读的 settings.json。

    动机（2026-11-16 安全终验）：headless node 以非 root 用户跑，而入站 bash
    不受 exec_root 约束（见 guard 的 shell 判定），于是同用户可读的
    settings.json 里的明文 api_key 可被远端派活读走外传。
    支持 ``env:VAR`` 后，密钥可放进 root-only 的 systemd EnvironmentFile，
    settings.json 里只留一个无秘密的引用名。

    规则：
      · ``env:NAME`` → 取 os.environ[NAME]；缺失/空 → 抛 ValueError（fail-loud，
        绝不静默当无 key 继续，否则会以匿名请求打网关并产生难懂的 401）
      · 其它值原样返回（含空串，由调用方按各协议既有逻辑处理）
    **只在构建模型时解析**，不在配置读取层——否则 settings GET 会把明文
    回给前端，等于换个地方泄露。
    """
    val = str(raw or "")
    if not val.startswith("env:"):
        return val
    var = val[len("env:"):].strip()
    if not var:
        raise ValueError("api_key 写成 'env:' 但缺少变量名")
    got = os.environ.get(var, "")
    if not got:
        raise ValueError(
            f"api_key 引用环境变量 {var}，但该变量未设置或为空——"
            f"请在服务环境（如 systemd EnvironmentFile）中提供它"
        )
    return got


def _configure_codex_anthropic(
    kwargs: dict, cfg: dict, model: str | None, tag: dict, effort: str | None,
) -> None:
    saved = cfg.get("extra_body")
    saved = dict(saved) if isinstance(saved, dict) else {}
    nested = saved.pop("extra_body", None)
    extra = {**saved, **(nested if isinstance(nested, dict) else {})}
    output_config = extra.pop("output_config", None)
    output_config = dict(output_config) if isinstance(output_config, dict) else {}
    # An explicit conversation choice supersedes saved effort. Auto keeps a
    # configured effort only if the saved tag permits that exact level.
    body_effort = output_config.pop("effort", None)
    gateway_effort = extra.pop("reasoning_effort", None)
    configured_effort = extra.pop("effort", None) or gateway_effort or body_effort
    if effort is None and configured_effort in (codex_efforts(cfg, model) or ()):
        effort = configured_effort
    field = tag.get("anthropic_effort_field") or "output_config"

    # Request identity and history are owned by the model factory and serializer.
    for key in ("model", "messages", "system", "stream", "thinking", "thinking_budget",
                "budget_tokens", "enable_thinking"):
        extra.pop(key, None)
    if effort is not None:
        if field == "reasoning_effort":
            # A constructor/SDK kwarg named reasoning_effort is an alias for
            # output_config.effort in LangChain. SDK extra_body stays on the wire.
            extra["reasoning_effort"] = effort
        else:
            output_config["effort"] = effort
    if output_config:
        kwargs["output_config"] = output_config
    if "betas" in extra:
        kwargs["betas"] = extra.pop("betas")
    if extra:
        kwargs["model_kwargs"] = {"extra_body": extra}


def _model_headers(session_id: str | None) -> dict[str, str]:
    """Use one session identity for both gateway routing headers, including subagents."""
    headers = {"User-Agent": ginno_user_agent()}
    if session_id:
        headers["x-session-id"] = session_id
        headers["X-Hybrid-Session-Id"] = session_id
    return headers
