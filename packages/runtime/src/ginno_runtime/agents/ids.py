"""Agent id 的校验、生成与占用判定（从 agents/registry.py 拆出，纯搬移）。

registry 继续 re-export 全部符号，外部调用方零改动。
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path

from .. import paths


def _agent_path(agent_id: str) -> Path:
    return paths.agents_dir() / f"{agent_id}.json"


# P04：ID 是文件名 / 目录名 / 寻址键，排除路径分隔、保留字、大小写与
# Unicode 规范化冲突（只收 ASCII 小写 slug）。
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_RESERVED_AGENT_IDS = {"subagents", "tombstones", "drafts"}
_TOMBSTONE_DIR = "tombstones"


def validate_agent_id(agent_id: str) -> str:
    """返回规范化 id；非法即 ValueError（路径穿越 / 保留字 / 超长）。"""
    aid = str(agent_id or "").strip()
    if not aid or not _AGENT_ID_RE.match(aid):
        raise ValueError(
            "agent id must match [a-z0-9][a-z0-9_-]{0,63} (ascii lowercase slug)"
        )
    if aid in _RESERVED_AGENT_IDS:
        raise ValueError(f"agent id {aid!r} is reserved")
    return aid


def _tombstone_path(agent_id: str) -> Path:
    return paths.agents_dir() / _TOMBSTONE_DIR / f"{agent_id}.json"


def id_is_taken(agent_id: str) -> bool:
    """ID 不可复用：现存配置、遗留私有目录（记忆等）或墓碑任一存在即视为占用。"""
    return (
        _agent_path(agent_id).exists()
        or (paths.agents_dir() / agent_id).exists()
        or _tombstone_path(agent_id).exists()
    )


def generate_agent_id(name: str = "") -> str:
    """服务端生成稳定、唯一的 ID（P04-01）：名字可 slug 化则用名字，否则
    ``agent-<8hex>``；冲突追加 -2/-3…，不覆盖、不复用已删除 ID。"""
    base = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-")
    base = re.sub(r"-{2,}", "-", base)[:48]
    if not base or not _AGENT_ID_RE.match(base) or base in _RESERVED_AGENT_IDS:
        base = f"agent-{secrets.token_hex(4)}"
    if not id_is_taken(base):
        return base
    for n in range(2, 1000):
        cand = f"{base}-{n}"
        if not id_is_taken(cand):
            return cand
    return f"{base}-{secrets.token_hex(4)}"
