"""Instincts 数据模型与配置（docs/instincts-design.md §4/§10.1）。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from .. import paths

DOMAINS = ("tool-usage", "code-style", "workflow", "security", "user-preference")
STATUSES = ("pending", "active", "evolved", "pruned", "conflict")
SOURCES = ("permission-deny", "user-correction", "retry-recover", "manual")

# 单个智能体本能库内的证据引用上限（导出默认不带；导入一律剥离）。
MAX_EVIDENCE_REFS = 20


def meets_confidence(inst, minimum: float | None) -> bool:
    """自动学习门槛只管「有分数」的规则。

    ``confidence is None`` 表示显式人工规则（人手写、没有分数可谈）：不虚构
    分数，也不拿学习门槛去拦它。自动学习条目（permission-deny /
    user-correction / retry-recover）必须带分数并达到 ``minimum``；缺分数的
    学习条目按不达标处理（宁可少注入）。
    """
    if minimum is None:
        return True
    if inst.confidence is None:
        return inst.source == "manual"
    return inst.confidence >= minimum


@dataclass
class InstinctsConfig:
    """settings.json `instincts` 段（§10.1；缺省全开但注入门槛 0.7）。"""

    enabled: bool = True
    capture: bool = True
    inject_enabled: bool = True
    inject_min_confidence: float = 0.7
    inject_max_n: int = 6
    inject_token_budget: int = 600
    template_threshold: int = 3  # 同类 tool_denied 观察达到该次数 → 生成 pending
    decay_days: int = 90
    # L2 observer（docs/instincts-design.md §6/§10.1）：provider 空 = 跟随
    # 主模型（默认 provider）；model_id 空 = 供应商默认模型。推荐显式配置
    # flash/Haiku 级小模型降本。2026-11-15 前空串语义是「禁用 LLM」，导致
    # 默认安装下纠偏永不总结（管理页空转），恢复设计稿语义。
    observer_model: str = ""
    observer_model_id: str = ""
    min_observations: int = 20  # 非纠偏观察（tool_denied 等）达到该数触发分析
    correction_min_observations: int = 3  # 纠偏观察低频高价值，单独低门槛
    analyze_gap_min: int = 5    # 两次分析最小间隔（分钟）
    # LLM trigger 泛化增强档（默认关，零 LLM 模板路径不变）：模板生成的
    # pending 规则由小模型把 args_repr 改写为泛化 trigger（一次调用，
    # 失败回退模板原文——§14.3 观察噪声的 P1 解法，做成 opt-in）。
    trigger_distill: bool = False


def _read_settings() -> dict[str, Any]:
    p = paths.settings_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text() or "{}")
    except json.JSONDecodeError:
        return {}


def load_instincts_config(settings: dict[str, Any] | None = None) -> InstinctsConfig:
    """从 settings 文档读 instincts 段（透传端点自动可见，无需改 settings API）。"""
    doc = settings if settings is not None else _read_settings()
    raw = doc.get("instincts") or {}
    cfg = InstinctsConfig()
    if isinstance(raw.get("trigger_distill"), bool):
        cfg.trigger_distill = raw["trigger_distill"]
    for k in ("enabled", "capture", "inject_enabled"):
        if isinstance(raw.get(k), bool):
            setattr(cfg, k, raw[k])
    for k in ("inject_min_confidence",):
        v = raw.get(k)
        if isinstance(v, (int, float)):
            setattr(cfg, k, float(v))
    for k in ("inject_max_n", "inject_token_budget", "template_threshold", "decay_days",
              "min_observations", "correction_min_observations", "analyze_gap_min"):
        v = raw.get(k)
        if isinstance(v, int) and v > 0:
            setattr(cfg, k, v)
    for k in ("observer_model", "observer_model_id"):
        v = raw.get(k)
        if isinstance(v, str):
            setattr(cfg, k, v.strip())
    return cfg


@dataclass
class Instinct:
    """一条原子行为规则：trigger（何时适用）+ behavior（该做什么）+ 置信度。

    YAML 一文件一条（id 即文件名）；字段语义见设计文档 §4.1。
    """

    id: str
    trigger: str
    behavior: str
    # None = 没有分数。显式人工规则（source=manual 且未给分数）默认如此：
    # 产品方案 P12「手写规则不虚构置信度」。自动学习条目一律带分数。
    confidence: float | None = None
    # P12（agent-product-review §8.1）：agent_id 是不可变所有者，决定存储
    # 根目录 agents/<agent_id>/instincts/；project_slug 只是触发条件。
    agent_id: str = ""
    revision: int = 1
    # 导入溯源键 ``<源 agent_id>|<源 id>``（跨人导入重建 ID 时写入；本人规则为空）。
    # 重复导入同一份导出按它去重，不产生副本。
    origin_key: str = ""
    # 原始证据引用（session_id/turn_id/观察时间）——只读审计用，不进注入。
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    domain: str = "tool-usage"
    scope: str = "project"  # project | global
    project_slug: str = ""
    source: str = "manual"
    status: str = "pending"
    evidence: dict[str, Any] = field(
        default_factory=lambda: {
            "observed": 0,
            "applied": 0,
            "uncorrected": 0,
            "corrected": 0,
            "last_seen": "",
        }
    )
    created: str = ""
    updated: str = ""
    evolved_to: str | None = None

    @property
    def unscored_manual(self) -> bool:
        """人手写且没有分数：不受学习门槛约束，也不参与自动衰减。"""
        return self.source == "manual" and self.confidence is None

    def to_yaml_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["evolved_to"] = self.evolved_to
        return d

    @staticmethod
    def from_yaml_dict(d: dict[str, Any]) -> "Instinct":
        known = {f for f in Instinct.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in d.items() if k in known}
        refs = clean.get("evidence_refs") or []
        clean["evidence_refs"] = [dict(r) for r in refs if isinstance(r, dict)][-MAX_EVIDENCE_REFS:]
        try:
            clean["revision"] = max(1, int(clean.get("revision") or 1))
        except (TypeError, ValueError):
            clean["revision"] = 1
        clean["agent_id"] = str(clean.get("agent_id") or "")
        raw_conf = clean.get("confidence")
        try:
            clean["confidence"] = None if raw_conf is None else min(1.0, max(0.0, float(raw_conf)))
        except (TypeError, ValueError):
            clean["confidence"] = None
        ev = clean.get("evidence") or {}
        clean["evidence"] = {
            "observed": int(ev.get("observed", 0)),
            "applied": int(ev.get("applied", 0)),
            "uncorrected": int(ev.get("uncorrected", 0)),
            "corrected": int(ev.get("corrected", 0)),
            "last_seen": str(ev.get("last_seen", "")),
        }
        return Instinct(**clean)
