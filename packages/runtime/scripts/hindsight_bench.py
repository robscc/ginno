"""Synthetic Ginno vs Hindsight recall smoke test. Never reads a user's memory."""

import asyncio
import json
import os
import statistics
import tempfile
import time
from pathlib import Path

CASES = (
    ("Aurora release builds use runner CEDAR17.", "Aurora release runner", "CEDAR17"),
    ("Orchid analytics uses database LILAC24.", "Orchid analytics database", "LILAC24"),
    ("星河项目的测试机编号是 MANGO31。", "星河项目测试机编号", "MANGO31"),
    ("北斗项目的报表模板编号是 PINE42。", "北斗项目报表模板", "PINE42"),
    ("The owner of the Quartz migration is SAGE59.", "Who coordinates moving Quartz?", "SAGE59"),
    ("晨曦项目每周例会使用会议室 PEAR68。", "晨曦团队在哪里开周会？", "PEAR68"),
)


async def measure(search):
    from ginno_runtime.token_count import count_tokens, counter_name

    times, hits, tokens, ranks = [], [], [], []
    for _ in range(2):
        for _, query, expected in CASES:
            start = time.perf_counter()
            rows = (await search(query))[:3]
            times.append((time.perf_counter() - start) * 1000)
            texts = [row["text"] for row in rows]
            tokens.append(count_tokens("\n".join(texts)))
            hits.append(any(expected in text for text in texts))
            ranks.append(next((i for i, text in enumerate(texts, 1) if expected in text), 0))
    n = len(CASES)
    return {"queries": n, "hits_at_3": sum(hits[:n]), "repeat_hits_at_3": sum(hits[n:]),
            "stable_rank": sum(a == b for a, b in zip(ranks[:n], ranks[n:], strict=True)),
            "median_ms": round(statistics.median(times), 2), "median_text_tokens": statistics.median(tokens),
            "counter": counter_name()}


async def compare(root):
    from ginno_runtime.memory.hindsight import bank_for
    from ginno_runtime.memory.recall import recall_memory
    from ginno_runtime.tools.memory_tools import build_memory_tools

    (root / "MEMORY.md").write_text("\n".join(f"- {fact}" for fact, _, _ in CASES), encoding="utf-8")

    async def local(query):
        return recall_memory(query, "", 3)

    print("Ginno", json.dumps(await measure(local)), flush=True)
    print("Synthetic bank", bank_for("bench"), flush=True)
    tools = {tool.name: tool for tool in build_memory_tools("bench", "hindsight", "bench")}

    async def remote(query):
        result = await tools["memory_recall"].ainvoke({"query": query, "limit": 3})
        if not result["ok"]:
            raise RuntimeError(result["error"])
        return result["hits"]

    for fact, _, _ in CASES:
        result = await tools["hindsight_retain"].ainvoke({"content": fact})
        if not result["ok"]:
            raise RuntimeError(result["error"])
    print("Hindsight", json.dumps(await measure(remote)))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(HOME=tmp, GINNO_HOME=tmp)
        asyncio.run(compare(Path(tmp)))
