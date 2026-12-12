#!/usr/bin/env python3
"""模型请求延迟分位报表（数据来自用量日志，见 model_timing 的字段说明）。

回答：各来源/模型的首片延迟、首 token 延迟、流式时长、模型步骤间隔
（gap）与其中工具执行的占比、退避等待分别是多少（p50/p95/max），
缓存命中率多少——给「检查点移出循环」之类的优化提供前后对比基线。

复跑：
    uv run --directory packages/runtime python scripts/usage_latency_report.py --days 7
    uv run --directory packages/runtime python scripts/usage_latency_report.py --days 7 --sources chat,subagent

无写入、无网络；只读 ~/.ginno/usage/requests-YYYY-MM-DD.jsonl。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ginno_runtime.usage_latency import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
