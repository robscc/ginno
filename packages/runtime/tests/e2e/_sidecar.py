"""Packaged-sidecar 生命周期工具（e2e 共用）。

背景（2026-10-29 清理 45 个孤儿 dist sidecar 的教训）：PyInstaller 打包的
sidecar 会忽略 SIGTERM，``finally: proc.terminate()`` 只对快退出者有效，
测试崩溃/超时路径下泄漏的进程全部变成 launchd 孤儿，积累后占内存还可能
持锁。本模块提供两层防线：

1. :func:`spawn_sidecar` 独立进程组启动 + :func:`stop_sidecar`
   TERM→等→KILL 进程组的强拆（子进程一并带走）；
2. :func:`stop_spawned_sidecars` 在会话结束时清理本 pytest 进程启动的
   sidecar。每个 xdist worker 持有自己的子进程句柄。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path

# PyInstaller bootloader 对 TERM 的处理不可靠（实测 45 个泄漏进程全部
# 无视 SIGTERM），等待窗口给正常退出留个机会即可，超时直接 KILL。
_TERM_GRACE_S = 5.0

_SPAWNED: set[subprocess.Popen] = set()


# 测试进程的真实家目录。必须在任何 fixture 改写 ``$HOME`` 之前取（模块导入期）。
_REAL_HOME = os.path.realpath(os.environ.get("HOME") or "/nonexistent")


def looks_like_sidecar(args) -> bool:
    """``args`` 是否是「启动 runtime」的子进程调用（守卫的识别规则）。

    只认两种形态，避免把 ``rg ginno-runtime`` 这类搜索命令误当 sidecar 而改掉它们的
    ``HOME``：
    - 命令本身就是 runtime 二进制（``…/dist/ginno-runtime``，含 frozen 模式下
      ``--native-host`` 的直接调用）；
    - 解释器启动 runtime：``uv run ginno-runtime``、``python -m ginno_runtime…``、
      ``python -c "…ginno_runtime…"``。
    单个字符串（程序路径或 ``shell=True`` 的命令串）按「含 runtime 名字」从严处理。
    """
    if isinstance(args, (str, bytes)):
        text = args.decode(errors="replace") if isinstance(args, bytes) else args
        return "ginno-runtime" in text or "ginno_runtime" in text
    argv = [str(a) for a in args]
    if not argv:
        return False
    if "ginno-runtime" in os.path.basename(argv[0]) or "ginno_runtime" in argv[0]:
        return True
    interp = os.path.basename(argv[0])
    if interp == "uv":
        return any("ginno-runtime" in os.path.basename(a) or "ginno_runtime" in a for a in argv[1:3])
    if interp.startswith("python"):
        for i, tok in enumerate(argv[1:], start=1):
            if tok in ("-m", "-c") and i + 1 < len(argv):
                return "ginno_runtime" in argv[i + 1] or "ginno-runtime" in argv[i + 1]
        return False
    return False


def opt_out_of_default_mcp(home: str | os.PathLike[str]) -> Path | None:
    """让测试数据目录不带默认的 Playwright MCP；返回写入的配置路径（未写则 None）。

    背景（2026-12-05 实测）：首启布局 ``paths.ensure_layout`` 只在 ``mcp/mcp.json``
    缺失或为空时种入默认 MCP，其中 playwright 是
    ``npx -y @playwright/mcp@latest --headless --browser chrome``。根夹具
    ``isolated_home`` 给 ``<tmp_path>/mcp/mcp.json`` 写了空服务列表来挡掉它，但三十多个
    e2e 把数据目录设在 ``<tmp_path>`` 的子目录（如 ``home/``）——空列表不在它们的数据
    目录里，服务一起动就联网拉包并拉起一个无头 Chrome（一个 10 秒的用例里全程在跑）。

    规则：``<home>/mcp/mcp.json`` 缺失或为空 → 写入 ``{"mcpServers": {}}``；已有非空
    配置（测试自己写的，含显式要测 Playwright MCP 的）→ 一个字节都不动。
    """
    cfg = Path(home) / "mcp" / "mcp.json"
    if cfg.exists() and cfg.stat().st_size > 0:
        return None
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    return cfg


def require_test_home(env: dict | None = None) -> str:
    """Check the test data root before constructing any checkpoint writer."""
    env = dict(os.environ) if env is None else env
    gh = env.get("GINNO_HOME")
    if not gh:
        raise RuntimeError(
            "测试启动 sidecar 必须显式设置 GINNO_HOME（否则会读写用户真实的 ~/.ginno）；"
            "参见 _sidecar.guard_test_home"
        )
    real_data_dir = os.path.join(_REAL_HOME, ".ginno")
    if os.path.realpath(gh) == os.path.realpath(real_data_dir):
        raise RuntimeError(
            f"测试不得把 GINNO_HOME 指向用户真实数据目录 {real_data_dir}；"
            "参见 _sidecar.guard_test_home"
        )
    return gh


def guard_test_home(env: dict | None) -> dict:
    """测试起 sidecar 的兜底隔离：返回新 env，不改入参。

    背景（2026-12-05 第四次改写用户浏览器清单）：运行时启动任务
    ``browser_connector_setup`` 会把 Native Messaging 清单写到
    ``~/Library/Application Support/*/NativeMessagingHosts``，其中 ``~`` 取自子进程的
    ``$HOME``。根夹具 ``isolated_home`` 只能重定向 *进程内* 的目标目录，管不到测试
    自己 ``Popen`` 出去的 sidecar；而 46 个借用 ``_spawn`` 的文件之外，还有三十多个
    测试自己拼 ``dict(os.environ, GINNO_HOME=tmp, ...)``——只换 ``GINNO_HOME``、
    ``HOME`` 原样继承真实值——一跑就把用户已安装的浏览器连接器指向一个随后被删的
    临时目录。

    规则：
    - 没设 ``GINNO_HOME`` → 报错。测试起 sidecar 却不指定数据目录，等于直接读写
      用户真实的 ``~/.ginno``。
    - ``GINNO_HOME`` 指向用户真实数据目录 → 报错，同上。
    - 调用方已把 ``HOME`` 指到别处 → 原样返回（尊重显式隔离）。
    - 其余（``HOME`` 缺失或仍是真实家目录）→ ``HOME`` 同步为 ``GINNO_HOME``，与
      ``_isolated_sidecar.build_isolated_env`` 的语义一致。

    同时（2026-12-05）：数据目录里没有 MCP 配置时写一份空服务列表，见
    :func:`opt_out_of_default_mcp`——否则首启布局会种入默认的 Playwright MCP，
    每起一个 sidecar 就拉起一个无头 Chrome。测试自己写了配置的不会被碰。
    """
    env = dict(os.environ if env is None else env)
    gh = require_test_home(env)
    opt_out_of_default_mcp(gh)
    home = env.get("HOME")
    if home and os.path.realpath(home) != _REAL_HOME:
        return env
    env["HOME"] = gh
    return env


def spawn_sidecar(bin_path, env: dict, err=None, cwd=None) -> subprocess.Popen:
    """独立进程组启动 packaged sidecar（``setsid`` 语义）。

    进程组是 stop_sidecar 能连子进程一起强拆的前提；Popen 默认同组，
    killpg 会误伤 pytest 自己。``bin_path`` 可为 str 或 argv 列表（源码模式
    ``uv run …``）；``cwd`` 缺省继承当前进程，与旧行为一致。``env`` 会先经
    :func:`guard_test_home` 兜底隔离 ``HOME``。
    """
    argv = list(bin_path) if isinstance(bin_path, (list, tuple)) else [str(bin_path)]
    # 自建 env 的调用方兜底：HOME 未隔离则同步到 GINNO_HOME（见 guard_test_home）。
    env = guard_test_home(env)
    proc = subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=err if err is not None else subprocess.DEVNULL,
        cwd=cwd,
        start_new_session=True,
    )
    _SPAWNED.add(proc)
    return proc


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        # 组已消失（或无权限）——进程自身补一枪，容忍同样的失败
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def stop_sidecar(proc: subprocess.Popen) -> None:
    """TERM 进程组 → 宽限等待 → KILL 进程组（幂等，进程已死则无操作）。"""
    if proc.poll() is None:
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=_TERM_GRACE_S)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                return  # 留给会话清理再试
    _SPAWNED.discard(proc)


def stop_spawned_sidecars() -> None:
    """会话兜底，仅清理本进程经 spawn_sidecar 启动的子进程。"""
    for proc in tuple(_SPAWNED):
        stop_sidecar(proc)
