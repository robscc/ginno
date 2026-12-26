"""Synthetic StateGraph benchmark. Run from packages/runtime with .venv/bin/python.

Use --baseline DIR containing the old checkpointer.py and state.py (e.g.
from git show HEAD:packages/runtime/src/ginno_runtime/{file}). Each cell
uses a separate process, a temporary HOME, real JSONL and fsync. RSS is the
worker high-water mark including graph setup, not just the fingerprint cache.
"""

import argparse
import importlib.util
import json
import os
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier


def load(directory, name):
    if not directory:
        return __import__("ginno_runtime." + name, fromlist=[name])
    spec = importlib.util.spec_from_file_location(
        "ginno_runtime._bench_" + name, Path(directory) / (name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def worker(args, n, sessions, width):
    from langchain_core.messages import HumanMessage, ToolMessage
    from langgraph.graph import StateGraph, START, END

    ck = load(args.baseline, "checkpointer")
    state = load(args.baseline, "state")
    barrier = Barrier(sessions, timeout=120)
    samples = []

    class Timed(ck.FileCheckpointer):
        def _msgs_fingerprint(self, msgs):
            start = time.perf_counter_ns()
            result = super()._msgs_fingerprint(msgs)
            self.elapsed += time.perf_counter_ns() - start
            self.count += len(msgs)
            return result

        def put(self, config, checkpoint, metadata, new_versions):
            self.elapsed = self.count = 0
            size = len(checkpoint["channel_values"].get("messages", []))
            measure = size > n
            cold = size == n + 1
            if measure:
                barrier.wait()
                if cold:
                    self._drop_caches(config["configurable"]["thread_id"])
            stats = getattr(self, "stats", None)
            if stats is not None:
                stats.clear()
            start = time.perf_counter_ns()
            result = super().put(config, checkpoint, metadata, new_versions)
            ms = (time.perf_counter_ns() - start) / 1e6
            if measure:
                if stats is None:
                    # Legacy serialized the live prefix and tail in separate calls.
                    stats = {
                        "serialized": self.count,
                        "fingerprint_ns": self.elapsed,
                        "hits": 0,
                        "fallbacks": 1,
                    }
                samples.append(
                    (
                        cold,
                        ms,
                        stats["fingerprint_ns"] / 1e6,
                        stats["serialized"],
                        stats["hits"],
                        stats["fallbacks"],
                        stats.get("parent_hits", 0),
                    )
                )
            return result

    def run(i):
        saver = Timed("bench")
        graph = StateGraph(state.AgentState)
        prev = START

        def append(s):
            return {"messages": [HumanMessage(content="tail")]}

        for j in range(args.repeats + 1):
            name = f"append{j}"
            graph.add_node(name, append)
            graph.add_edge(prev, name)
            prev = name
        graph.add_edge(prev, END)
        messages = [
            ToolMessage(content="x" * width, id=str(k), tool_call_id=f"t{k}") for k in range(n)
        ]
        graph.compile(checkpointer=saver).invoke(
            {"messages": messages}, {"configurable": {"thread_id": f"s{i}"}}, durability="sync"
        )

    with ThreadPoolExecutor(sessions) as pool:
        list(pool.map(run, range(sessions)))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1048576 if sys.platform == "darwin" else 1024
    )
    for cold in (True, False):
        rows = [r for r in samples if r[0] == cold]
        assert len(rows) == sessions * (1 if cold else args.repeats)
        print(
            json.dumps(
                dict(
                    version="before" if args.baseline else "after",
                    n=n,
                    sessions=sessions,
                    width=width,
                    phase="cold" if cold else "warm",
                    put_ms=round(statistics.median(r[1] for r in rows), 3),
                    fp_ms=round(statistics.median(r[2] for r in rows), 3),
                    serialized=statistics.median(r[3] for r in rows),
                    hits=sum(r[4] for r in rows),
                    fallbacks=sum(r[5] for r in rows),
                    parent_hits=sum(r[6] for r in rows) if not args.baseline else None,
                    rss_mib=round(rss, 1),
                    fp_bytes=ck.FileCheckpointer.fingerprint_bytes() if not args.baseline else None,
                )
            )
        )


def compare_serialization():
    """Measure encoding only, with one live history and no cached answers."""
    from langchain_core.messages import ToolMessage
    from ginno_runtime.checkpointer import FileCheckpointer

    dumps = FileCheckpointer.serde.dumps_typed
    for n, width in ((9920, 64), (620, 16384)):
        messages = [
            ToolMessage(content="x" * width, id=str(i), tool_call_id=str(i)) for i in range(n)
        ]
        for batch in (1, 128, n):
            samples = []
            for _ in range(7):
                start = time.perf_counter_ns()
                if batch == 1:
                    encoded = [dumps(m) for m in messages]
                else:
                    encoded = [dumps(messages[i : i + batch]) for i in range(0, n, batch)]
                samples.append((time.perf_counter_ns() - start) / 1e6)
                del encoded
            print(
                json.dumps(
                    dict(n=n, width=width, batch=batch, ms=round(statistics.median(samples), 3))
                )
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline")
    p.add_argument("--cell", nargs=3, type=int)
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--matrix", action="store_true", help="cross all sizes with all session counts")
    p.add_argument("--compare-serialization", action="store_true")
    args = p.parse_args()
    if args.compare_serialization:
        with tempfile.TemporaryDirectory() as d:
            os.environ.update(HOME=d, GINNO_HOME=d)
            compare_serialization()
    elif args.cell:
        with tempfile.TemporaryDirectory() as d:
            os.environ.update(HOME=d, GINNO_HOME=d)
            worker(args, *args.cell)
    else:
        for n, width in [(100, 64), (620, 64), (2480, 64), (9920, 64), (24800, 64), (620, 16384)]:
            for sessions in [1, 4, 8] if args.matrix or n == 9920 else [1]:
                subprocess.run(
                    [
                        sys.executable,
                        __file__,
                        *sys.argv[1:],
                        "--cell",
                        str(n),
                        str(sessions),
                        str(width),
                    ],
                    check=True,
                )
