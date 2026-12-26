"""scripts/filter_build_output.py —— runtime 构建日志过滤器回归。

背景（2026-12-26 v0.8.0 Release run 51957290933 连续两次失败）：
macOS runner 的日志管道在 PyInstaller 末尾 `Executing: strip -S ...` 突发输出时
被写满，stdout 非阻塞 → BSD `grep -vE` 报 `grep: stdout: Resource temporarily
unavailable`（EAGAIN），`set -o pipefail` 下整条构建失败（PyInstaller 实际已成功）。
过滤器必须在 EAGAIN 时重试写入，并保留原有噪音行过滤语义。
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "filter_build_output.py"
_WARNING = (
    r"WARNING: (Failed to collect submodules for .(langchain_openai|langchain_anthropic)\.middleware."
    r"|Failed to collect submodules for .pandas\.plotting\._matplotlib."
    r"|Library (user32|msvcrt) required via ctypes not found)"
)


def _load():
    spec = importlib.util.spec_from_file_location("filter_build_output", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_keeps_real_lines_and_drops_noise():
    mod = _load()
    import re

    patterns = [re.compile(_WARNING)]
    dropped = [
        "2529 WARNING: Failed to collect submodules for 'langchain_openai.middleware' because importing raised",
        "WARNING: Failed to collect submodules for 'pandas.plotting._matplotlib' because importing raised",
        "WARNING: Library user32 required via ctypes not found",
    ]
    kept = [
        "149871 INFO: Executing: strip -S /tmp/bincache/PIL/_imaging.cpython-312-darwin.so",
        "149763 INFO: Build complete! The results are available in: /dist",
        "WARNING: something else entirely",
    ]
    for line in dropped:
        assert not mod.keep(line, patterns), line
    for line in kept:
        assert mod.keep(line, patterns), line


def test_emit_retries_on_blocking_io_and_writes_everything():
    mod = _load()
    calls = []

    def fake_write(fd, view):
        calls.append(bytes(view))
        if len(calls) == 1:
            raise BlockingIOError
        if len(calls) == 2:
            raise BlockingIOError
        # 故意只写一部分，模拟短写
        return min(4, len(view))

    written = bytearray()

    def capture(fd, view):
        # 复刻真实 os.write：把 fake_write 的返回值拼到缓冲
        n = fake_write(fd, view)
        written.extend(bytes(view[:n]))
        return n

    sleeps = []
    mod.emit(b"a warning line\nsecond\n", write=capture, sleep=sleeps.append)
    assert bytes(written) == b"a warning line\nsecond\n"
    assert sleeps == [0.02, 0.02]


def test_emit_stops_quietly_on_broken_pipe():
    mod = _load()

    def broken(fd, view):
        raise BrokenPipeError

    mod.emit(b"line\n", write=broken, sleep=lambda _: pytest.fail("must not sleep"))


def test_script_end_to_end_filters_like_grep_v_e():
    payload = (
        "INFO: start\n"
        "WARNING: Library user32 required via ctypes not found\n"
        "INFO: Executing: strip -S /tmp/x.so\n"
        "INFO: Build complete!\n"
    )
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), _WARNING],
        input=payload.encode(),
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.decode() == (
        "INFO: start\n"
        "INFO: Executing: strip -S /tmp/x.so\n"
        "INFO: Build complete!\n"
    )


def test_makefile_runtime_uses_filter_instead_of_grep():
    makefile = (_SCRIPT.parents[1] / "Makefile").read_text(encoding="utf-8")
    runtime_recipe = makefile.split("\nruntime:", 1)[1].split("\n\n", 1)[0]
    assert "scripts/filter_build_output.py" in runtime_recipe
    assert "grep -vE" not in runtime_recipe
