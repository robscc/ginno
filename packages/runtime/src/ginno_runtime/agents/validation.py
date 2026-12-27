"""Agent 配置字段校验与异常类型（从 agents/registry.py 拆出，纯搬移）。

registry 继续 re-export 全部符号，外部调用方零改动。
"""

from __future__ import annotations

import logging
from typing import Any

from .. import providers as prov_mod
from ..skills.policy import validate_skill_policy


class AgentArchivedError(ValueError):
    """对已归档智能体的写操作（P04-05：归档后只读）。"""


class AgentRevisionConflict(ValueError):
    """PUT 携带的 expected_revision 与磁盘不一致（P04-06 多窗口冲突）。"""

    def __init__(self, agent_id: str, expected: int, current: int):
        super().__init__(
            f"agent {agent_id!r} revision conflict: expected {expected}, current {current}"
        )
        self.agent_id = agent_id
        self.expected = expected
        self.current = current


class AgentModelBindingError(ValueError):
    """The agent's model is not a member of its bound config's ``models[]``.

    Decision Q3: the model binding is a HARD constraint on the selected
    config's model list (when that list is non-empty). The API layer maps
    this to HTTP 400 with the allowed values in the message.
    """


def validate_model_binding(provider: str | None, model: str | None) -> None:
    """Enforce model ∈ config.models[] (decision Q3).

    Skipped when: no model bound (empty → provider default), the config is
    unknown (legacy / deleted id — the edit page flags it instead), or the
    config lists no models (nothing to constrain against).
    """
    if not provider or not model:
        return
    cfg = prov_mod.get_config(provider)
    if not cfg:
        return
    models = cfg.get("models") or []
    if models and model not in models:
        raise AgentModelBindingError(
            f"Model {model!r} does not belong to config {cfg.get('name') or provider!r}; "
            f"available: {', '.join(models)}"
        )


def _binding_unchanged(stored: Any, name: str, provider: str, model: str) -> bool:
    """新提交的绑定与磁盘上已存的逐字段相同（供应商 + 模型都未改）。"""
    if not isinstance(stored, dict):
        return False
    for key in (name, name.lower()):
        prev = stored.get(key)
        if isinstance(prev, dict) and (
            str(prev.get("provider") or "").strip() == provider
            and str(prev.get("model") or "").strip() == model
        ):
            return True
    return False


def _require_known_provider(name: str, provider: str) -> None:
    """P14-04：显式覆盖不得指向未配置的供应商（幽灵供应商）。

    以前只校验「模型 ∈ 供应商 models[]」，而供应商本身不存在时整段校验被
    跳过，``{"provider": "ghost"}`` 照常落盘，到派发时才失效。供应商目录
    读失败同样拒绝（≠ 当作「全部未知」或「全部合法」）。"""
    from .. import providers as prov_mod

    try:
        known = prov_mod.load_providers()
    except Exception as e:  # noqa: BLE001 — 目录读失败 ≠ 空表
        raise ValueError(f"provider registry unavailable: {e}") from e
    if provider not in known:
        raise ValueError(f"subagent_models[{name!r}] references unknown provider {provider!r}")


def validate_subagent_models(
    value: Any, strict: bool = True, unchanged: dict | None = None,
) -> dict[str, dict[str, str]]:
    """Normalize + validate the per-type override map (design §2.1).

    ``unchanged``：该角色磁盘上已存的绑定表。与已存值逐字段相同的条目视为
    「未改字段」——即使其供应商事后被删（幽灵）也放行：UI 整表保存会把已存
    失效值原样带回，行内已按失效展示（P14-03），不能因为别处改了名字就把
    保存整体卡死。新增或改动的条目仍按 strict 全量校验。

    strict=True（create/update API 路径）：未知类型名 / 非法绑定 / 幽灵供应商
    直接抛错，拼写错误当场暴露。strict=False（_read 手改文件容错）：坏条目丢弃 +
    警告，不让一个畸形字段废掉整个 agent。返回清洗后的 map；null 条目 =
    UI 的 Inherit 项，规范化为缺席（缺席即继承）。"""
    if not value:
        return {}
    if not isinstance(value, dict):
        if strict:
            raise ValueError("subagent_models must be an object keyed by sub-agent type")
        logging.getLogger(__name__).warning(
            "agent subagent_models not a dict; ignored value=%r", value
        )
        return {}
    from ..subagent_types import load_subagent_types  # lazy: 注册表初始化顺序

    try:
        known = load_subagent_types()
    except Exception as e:  # noqa: BLE001 — 类型目录读失败 ≠ 空表（P14-04）
        if strict:
            raise ValueError(f"sub-agent type registry unavailable: {e}") from e
        # 读路径：目录暂不可用时保留原绑定不清洗，绝不把暂时读不到当成「未知类型」丢弃。
        logging.getLogger(__name__).warning(
            "subagent_types_unavailable; keeping stored bindings error=%s", e
        )
        return {
            str(k): {"provider": str((v or {}).get("provider") or ""), "model": str((v or {}).get("model") or "")}
            for k, v in value.items()
            if isinstance(v, dict)
        } if isinstance(value, dict) else {}
    out: dict[str, dict[str, str]] = {}
    for type_name, binding in value.items():
        name = str(type_name or "").strip().lower()
        try:
            if binding is None:
                continue  # null = 显式 Inherit（UI），语义上等于缺席——无需知道类型
            if not name or name not in known:
                raise ValueError(
                    f"unknown sub-agent type {name!r}; available: "
                    f"{', '.join(sorted(known)) or '(registry is empty)'}"
                )
            if not isinstance(binding, dict):
                raise ValueError(f"subagent_models[{name!r}] must be an object")
            provider = str(binding.get("provider") or "").strip()
            model = str(binding.get("model") or "").strip()
            if not provider:
                raise ValueError(f"subagent_models[{name!r}].provider is required")
            if strict and not _binding_unchanged(unchanged, name, provider, model):
                _require_known_provider(name, provider)
                try:
                    validate_model_binding(provider, model)
                except AgentModelBindingError as exc:
                    raise AgentModelBindingError(f"subagent_models[{name!r}]: {exc}") from exc
            out[name] = {"provider": provider, "model": model}
        except ValueError as e:
            if strict:
                raise
            logging.getLogger(__name__).warning(
                "agent subagent_models entry dropped: %s", e
            )
    return out


def _with_skill_policy(data: dict[str, Any]) -> dict[str, Any]:
    """create/update 入口的 skill_policy 严格校验（非法 mode/ref 直接抛 ValueError）。"""
    if "skill_policy" in data:
        data = dict(data)
        data["skill_policy"] = validate_skill_policy(data.get("skill_policy"))
    return data
def validate_instinct_policy(value: Any, strict: bool = True) -> dict[str, bool]:
    """Normalize + validate instinct_policy (P12). 缺省 → 全开。

    strict=True（create/update）：非对象直接抛错；strict=False（_read 手改
    文件容错）：畸形回落默认、未知键丢弃。只认 learn/apply 两个布尔。"""
    default = {"learn": True, "apply": True}
    if value is None or value == {}:
        return dict(default)
    if not isinstance(value, dict):
        if strict:
            raise ValueError("instinct_policy must be an object with learn/apply")
        logging.getLogger(__name__).warning(
            "agent instinct_policy not a dict; ignored value=%r", value
        )
        return dict(default)
    out = dict(default)
    for key in ("learn", "apply"):
        if key in value:
            if not isinstance(value[key], bool):
                if strict:
                    raise ValueError(f"instinct_policy.{key} must be a boolean")
                continue
            out[key] = value[key]
    return out
