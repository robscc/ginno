"""Instincts 注入管道（docs/instincts-design.md §8，P0）。

挂点 graph_prompts.build_turn_context（与 wiki 注入同层、同范式）；
volatile turn-context 层不进稳定 system 层（保 prefix cache）。
排序 confidence × relevance（词汇重叠，纯本地）；零命中不注入。

P12（agent-product-review §8.1）：只注入**绑定智能体本人**的 active 规则；
所有者从固定 session.agent_id 派生，身份不明/团队实例/记忆关闭一律不注入。
规则只是低优先级建议，不覆盖安全控制，也不会直接执行任何工具。
"""

from __future__ import annotations

from ..knowledge.injection import _INJECTION_PATTERNS
from .store import list_instincts
from .types import load_instincts_config


def _relevance(trigger: str, behavior: str, query: str) -> float:
    """trigger/behavior 与当前 query 的词汇重叠（0-1，本地无模型）。"""
    if not query:
        return 0.0
    q = set(query.lower().split())
    if not q:
        return 0.0
    words = set((trigger + " " + behavior).lower().split())
    overlap = len(q & words)
    return min(1.0, overlap / max(4, len(q) // 2))


def _rank_confidence(inst) -> float:
    """排序用分数：无分数的规则按 0.5 参与相关性排序（只影响先后，不影响是否注入）。"""
    return inst.confidence if inst.confidence is not None else 0.5


def select_for_injection(
    query: str, project_slug: str = "", agent_id: str = "", session_id: str = ""
) -> list:
    """按当前配置选出会被注入的条目（build_instinct_context 同口径）。

    只从**本人 active** 规则中过滤：项目（project 条目仅同项目触发，global
    条目不分项目）、置信度门槛（只管有分数的规则；人手写且无分数的规则是
    明确要求，不拦，见 types.meets_confidence）、条数上限。身份不明 / 团队实例 / 记忆关闭 /
    policy.apply=false → 空列表（零注入，绝不回退到别人的库）。
    """
    cfg = load_instincts_config()
    if not (cfg.enabled and cfg.inject_enabled):
        return []
    from .scope import resolve_scope

    scope = resolve_scope(agent_id, session_id)
    if scope is None or not scope.apply:
        return []
    cands = [
        i
        for i in list_instincts(
            scope.agent_id, status="active", min_confidence=cfg.inject_min_confidence
        )
        if i.scope == "global" or not project_slug or i.project_slug == project_slug
    ]
    if not cands:
        return []
    scored = sorted(
        ((_rank_confidence(i) * (0.5 + 0.5 * _relevance(i.trigger, i.behavior, query)), i) for i in cands),
        key=lambda t: -t[0],
    )[: cfg.inject_max_n]
    return [i for _s, i in scored]


def build_instinct_context(
    query: str,
    project_slug: str = "",
    agent_id: str = "",
    session_id: str = "",
    turn_id: str = "",
) -> str | None:
    """<instincts> 注入段；无合格条目返回 None（parts.append 跳过）。

    ``agent_id`` 必须由调用方从受信执行上下文（session.agent_id）传入；为空
    即身份不明 → 不注入。带 ``turn_id`` 时把**实际写入提示词**的 ID 登记到
    该 turn，收尾只对这些 ID 做 applied/corrected 结算。
    """
    try:
        cfg = load_instincts_config()
        from .scope import resolve_scope

        scope = resolve_scope(agent_id, session_id)
        if scope is None:
            return None
        selected = select_for_injection(query, project_slug, scope.agent_id, session_id)
        if not selected:
            return None

        lines: list[str] = []
        used: list[str] = []
        budget = cfg.inject_token_budget
        for i in selected:
            if i.confidence is None:
                # 显式人工规则没有分数：不往提示词里编一个。
                text = f"- {i.trigger}：{i.behavior}"
            else:
                text = f"- [{i.confidence:.1f}] {i.trigger}：{i.behavior}"
                if i.confidence < 0.6:
                    text += "（低置信，用户当前指令优先）"
            # 注入防御：机器生成正文命中 wrapper 伪造模式 → 拒注该条。
            body = i.trigger + i.behavior
            if any(p.search(body) for p in _INJECTION_PATTERNS):
                continue
            est = len(text) // 3 + 8  # 粗 token 估算（中文 ~3 char/token）
            if est > budget:
                break
            budget -= est
            lines.append(text)
            used.append(i.id)
        if not lines:
            return None
        from .capture import record_injection

        record_injection(scope.agent_id, session_id, turn_id, used)
        head = "历史会话沉淀的行为规则（有分数的按置信度排序，无分数的是用户手写要求；与用户当前指令冲突时以用户为准）："
        return "\n".join([head] + lines)
    except Exception:
        return None
