"""打包 sidecar e2e 的统一隔离夹具（SPEC.md §三「夹具、替身和环境隔离」）。

背景（2026-12-04 测试体检）：70 个 packaged 测试文件里只有
``test_packaged_import_health.py`` 同时重定向 ``HOME``，其余只设 ``GINNO_HOME``。
运行时启动任务 ``install_host()`` 会向 ``~/Library/Application Support/*/NativeMessagingHosts/``
写真实清单（``browser/native_host.py``）——``HOME`` 不隔离等于每个 e2e 都在改
用户机器上的浏览器配置。另有 19 个文件在端口被占时 ``pytest.skip``（固定端口
8899 被 4 个文件共用），冲突即静默跳过、假绿。

本模块把两件事收口：

- :func:`spawn_isolated` —— ``HOME`` 与 ``GINNO_HOME`` 同指临时目录，端口向内核
  要空闲 ephemeral port，绝不硬编码；
- :func:`wait_health` —— 轮询 ``/api/health``；子进程提前退出立即失败并附带
  stderr 末尾（默认 4000 字），超时同样附日志尾巴。

不要为它建 ``tests/e2e/conftest.py``（仓库红线：会遮蔽 ``conftest`` 模块名）。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import _sidecar as sc

# ginno 桌面版 / pnpm dev 的常驻端口：拿到即重取，杜绝「连到了别人的 sidecar」。
_RESERVED_PORTS = frozenset({8787, 3000})
# 继承 env 时剔除的前缀：GINNO_MOD_BROKER_SOCK/TOKEN 这类由桌面壳注入的变量
# 会把测试 sidecar 接到真实 broker 上；上一轮的 GINNO_FAKE_LLM 也不得泄漏。
_STRIPPED_ENV_PREFIXES = ("GINNO_",)
STDERR_TAIL_CHARS = 4000


class SidecarNotReady(RuntimeError):
    """sidecar 未在期限内就绪；message 已含 stderr 末尾。"""


def free_port() -> int:
    """向内核要一个当前空闲的 ephemeral port（绝不硬编码、绝不跳过）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    if port in _RESERVED_PORTS:
        return free_port()
    return port


def build_isolated_env(
    home: Path,
    port: int,
    *,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """``HOME`` 与 ``GINNO_HOME`` 同指 ``home``、``GINNO_RUNTIME_PORT``=port 的 env。

    默认从 ``os.environ`` 继承（PATH / 代理 / locale 等），但剔除所有 ``GINNO_*``。
    ``extra_env`` 最后写入，可显式覆盖任意键（如 ``GINNO_FAKE_LLM=1``、``NO_PROXY``）。
    """
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.startswith(_STRIPPED_ENV_PREFIXES)}
    # 剧本类变量（GINNO_FAKE_LLM_*，不含开关本身）是测试夹具经 os.environ 传给
    # 假模型的输入（monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", …)），必须透传——
    # 46 个借用方都靠这条约定驱动 ask_user / 审批 / knowledge 等剧本；
    # 开关 GINNO_FAKE_LLM 仍只由 extra_env 显式给出，不从环境继承。
    env.update({k: v for k, v in source.items() if k.startswith("GINNO_FAKE_LLM_")})
    env.update({
        "HOME": str(home),
        "GINNO_HOME": str(home),
        "GINNO_RUNTIME_PORT": str(port),
    })
    if extra_env:
        env.update(extra_env)
    return env


def stderr_tail(source, limit: int = STDERR_TAIL_CHARS) -> str:
    """stderr 日志末尾 ``limit`` 字；``source`` 可为 Path/str、二进制句柄或 None。"""
    if source is None:
        return "<no stderr captured>"
    try:
        if isinstance(source, (str, os.PathLike)):
            data = Path(source).read_bytes()
        else:
            data = source.read() or b""
    except OSError as e:
        return f"<stderr unavailable: {e}>"
    return data[-limit:].decode("utf-8", "replace")


def _is_healthy(port: int) -> bool:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
        if r.status != 200:
            return False
        return json.loads(r.read().decode("utf-8", "replace")).get("ok") is True


def wait_health(
    proc: subprocess.Popen,
    port: int,
    err_log=None,
    *,
    timeout_s: float = 60.0,
    interval_s: float = 0.4,
    monotonic=time.monotonic,
    sleep=time.sleep,
) -> None:
    """轮询 ``/api/health`` 直到 200 且 ``ok`` 为真。

    - 子进程先退出（``proc.poll()`` 非 None）→ 立刻抛 :class:`SidecarNotReady`，
      不再把剩余超时耗完；
    - 超时未就绪 → 同样抛 :class:`SidecarNotReady`；
    - 两种失败的 message 都附 ``err_log`` 末尾 4000 字。
    ``monotonic`` / ``sleep`` 可注入，便于单测用假时钟确定性推进。
    """
    deadline = monotonic() + timeout_s
    while True:
        exit_code = proc.poll()
        if exit_code is not None:
            raise SidecarNotReady(
                f"sidecar on :{port} exited early (exit={exit_code}) "
                f"before /api/health was ready\n--- stderr tail ---\n{stderr_tail(err_log)}"
            )
        try:
            if _is_healthy(port):
                return
        except Exception:  # URLError / ConnectionRefused / JSON decode：继续轮询
            pass
        if monotonic() >= deadline:
            raise SidecarNotReady(
                f"sidecar on :{port} did not become healthy in {timeout_s}s "
                f"(exit={proc.poll()})\n--- stderr tail ---\n{stderr_tail(err_log)}"
            )
        sleep(interval_s)


@dataclass
class IsolatedSidecar:
    """spawn_isolated 的返回值：进程 + 端口 + env + stderr 日志路径。"""

    proc: subprocess.Popen
    port: int
    home: Path
    env: dict[str, str]
    err_log: Path

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wait_health(self, timeout_s: float = 60.0) -> None:
        wait_health(self.proc, self.port, self.err_log, timeout_s=timeout_s)

    def stop(self) -> None:
        sc.stop_sidecar(self.proc)

    def __enter__(self) -> IsolatedSidecar:
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def spawn_isolated(
    home,
    bin_path,
    *,
    port: int | None = None,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
    err_log=None,
    cwd=None,
) -> IsolatedSidecar:
    """在隔离环境里起一个 packaged sidecar。

    - ``home``：临时目录；``HOME`` 与 ``GINNO_HOME`` 都指向它（native messaging
      清单等按 ``HOME`` 展开的写入全部落在临时目录）；
    - ``port``：缺省 :func:`free_port`；
    - ``err_log``：stderr 落盘位置，缺省 ``home/_e2e_sidecar_stderr.log``；
    - ``bin_path``：可执行文件路径，或 argv 列表（源码模式 ``uv run …``，
      配合 ``cwd`` 指向仓库）。

    进程走 ``_sidecar.spawn_sidecar``（独立进程组 + 会话级兜底回收）；
    结束用返回值的 ``stop()`` 或 ``with``。
    """
    home = Path(home)
    port = free_port() if port is None else port
    env = build_isolated_env(home, port, base_env=base_env, extra_env=extra_env)
    log_path = home / "_e2e_sidecar_stderr.log" if err_log is None else Path(err_log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as handle:
        # 子进程拿到的是 dup 后的 fd，父进程这边在 Popen 返回后即可关闭。
        proc = sc.spawn_sidecar(bin_path, env, err=handle, cwd=cwd)
    return IsolatedSidecar(proc=proc, port=port, home=home, env=env, err_log=log_path)


__all__ = [
    "IsolatedSidecar",
    "SidecarNotReady",
    "build_isolated_env",
    "free_port",
    "spawn_isolated",
    "stderr_tail",
    "wait_health",
]
