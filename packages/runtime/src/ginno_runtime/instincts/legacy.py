"""旧全局本能库的冻结与隔离（P12 §8.1 第 4 点）。

P12 之前规则按 ``instincts/global``、``instincts/projects/<slug>`` 存放，观察流
与分析位点在 ``instincts`` 根下——没有所有者信息。改造后所有读写都按
``agents/<agent_id>/instincts`` 寻址，旧目录不再被触达。

升级处置（幂等，可重复执行）：

1. **盘点**：只统计条目数/观察行数/版本，不记录正文（``inventory``）。
2. **冻结**：把旧规则目录、观察流、位点整目录**重命名**进
   ``instincts/legacy-quarantine/<batch>/``（同卷 rename，不复制、不删除），并写
   ``ledger.json``（源相对标识、版本、目标、完成状态）。回滚 = 改名回去。
3. **不自动迁移**：旧会话的当前身份不能证明历史归属，所以旧规则与旧采样
   一律「隔离待审、零注入」。要找回某条规则，走管理页导入（预览后只写目标人）。

``legacy_status`` 供管理页展示「有 N 条旧规则待审」。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEGACY_VERSION = 1
QUARANTINE_DIR = "legacy-quarantine"
_LEDGER = "ledger.json"

# 旧库的顶层条目（相对 ~/.ginno/instincts）。
_LEGACY_ITEMS = ("global", "projects", "observations.jsonl", "observer-state.json")


def _instincts_home() -> Path:
    from ..paths import home

    return home() / "instincts"


def _count_yaml(root: Path) -> int:
    return sum(1 for _ in root.rglob("*.yaml")) if root.is_dir() else 0


def _count_lines(p: Path) -> int:
    if not p.is_file():
        return 0
    try:
        return sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
    except OSError:
        return 0


def inventory() -> dict[str, Any]:
    """只读盘点（数字，不含正文）。"""
    root = _instincts_home()
    return {
        "version": LEGACY_VERSION,
        "rules": _count_yaml(root / "global") + _count_yaml(root / "projects"),
        "observations": _count_lines(root / "observations.jsonl"),
        "frozen": bool(ledger()),
        "present": any((root / item).exists() for item in _LEGACY_ITEMS),
    }


def ledger() -> dict[str, Any] | None:
    p = _instincts_home() / QUARANTINE_DIR / _LEDGER
    try:
        return json.loads(p.read_text(encoding="utf-8") or "null")
    except (OSError, ValueError):
        return None


def freeze_legacy_store() -> dict[str, Any]:
    """把仍在原位的旧库整目录移入隔离区；返回本次台账（无事可做返回既有台账或 None）。

    旧写入已不再发生（没有任何代码路径再写旧目录），所以「冻结」只需移走。
    异常上抛，由调用方（启动维护）吞掉——旧库留在原位也等于停用，零注入。
    """
    root = _instincts_home()
    sources = [item for item in _LEGACY_ITEMS if (root / item).exists()]
    if not sources:
        return ledger() or {}
    batch = f"legacy-v{LEGACY_VERSION}-{time.strftime('%Y%m%d-%H%M%S')}"
    target = root / QUARANTINE_DIR / batch
    target.mkdir(parents=True, exist_ok=True)
    moved: list[dict[str, Any]] = []
    for item in sources:
        dst = target / item
        (root / item).replace(dst)
        moved.append({
            "source": item,
            "target": f"{QUARANTINE_DIR}/{batch}/{item}",
            "version": LEGACY_VERSION,
            "state": "quarantined",
        })
    record = {
        "version": LEGACY_VERSION,
        "batch": batch,
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "entries": moved,
        "migrated": 0,
        "state": "frozen",
    }
    (root / QUARANTINE_DIR / _LEDGER).write_text(
        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return record
