"""真实 runtime 级回归（需打包产物）：自建 env 起 sidecar 不得改写用户的浏览器清单。

保护的行为：测试用「只换 ``GINNO_HOME``、不换 ``HOME``」的环境启动打包 sidecar 时，
runtime 启动任务 ``browser_connector_setup`` 写出的 Native Messaging 清单必须落在
隔离后的家目录里，用户真实的 ``~/Library/Application Support/*/NativeMessagingHosts``
（Linux 为 ``~/.config/*/NativeMessagingHosts``）逐字节不变。

这正是 2026-12-05 改写用户清单四次的故障形态（26 个 e2e 文件这样自建 env）；
守卫 ``_sidecar.guard_test_home`` 在 ``spawn_sidecar`` 与根夹具的 ``Popen`` 拦截两处生效。
本机没有打包产物时跳过（CI 的干净 runner 即如此）。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.request
from pathlib import Path

import pytest

import _sidecar as sc

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
_MANIFEST_NAME = "app.ginno.connector.json"


def _user_manifest_dirs() -> list[Path]:
    """用户真实家目录下各浏览器的 NativeMessagingHosts 目录（按平台）。"""
    home = Path.home()  # pytest 进程的 HOME 未被 isolated_home 改写
    if sys.platform == "darwin":
        return [home / "Library/Application Support" / b / "NativeMessagingHosts" for b in ("Google/Chrome", "Chromium", "Microsoft Edge")]
    root = home / ".config"
    return sorted(p for p in root.glob("*/NativeMessagingHosts")) if root.is_dir() else []


def _snapshot() -> dict[str, bytes | None]:
    return {str(d / _MANIFEST_NAME): (d / _MANIFEST_NAME).read_bytes() if (d / _MANIFEST_NAME).exists() else None for d in _user_manifest_dirs()}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_health(port: int, timeout: float = 45.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001 —— 启动期连接拒绝是预期内的
            last = exc
        time.sleep(0.25)
    raise AssertionError(f"sidecar on :{port} did not become healthy: {last!r}")


@pytest.mark.skipif(not RUNTIME_BIN.exists(), reason="packaged runtime not built")
def test_hand_built_env_sidecar_keeps_user_browser_manifests_untouched(tmp_path: Path):
    before = _snapshot()
    home = tmp_path / "home"
    home.mkdir()
    port = _free_port()
    # 故意沿用漏网测试的写法：只换 GINNO_HOME，HOME 继承真实值。
    env = dict(os.environ, GINNO_HOME=str(home), GINNO_RUNTIME_PORT=str(port))
    assert env.get("HOME") and Path(env["HOME"]) == Path.home(), "前置：env 里的 HOME 是真实家目录"

    err_log = tmp_path / "sidecar.err"
    with err_log.open("wb") as err:
        proc = sc.spawn_sidecar(str(RUNTIME_BIN), env, err=err)
    try:
        _wait_health(port)
        # 完成信号：启动任务已把清单写进隔离后的家目录（轮询，不用固定睡眠）
        deadline = time.time() + 30
        written: list[Path] = []
        while time.time() < deadline and not written:
            written = [p for p in home.rglob(_MANIFEST_NAME)]
            time.sleep(0.2)
        assert written, "runtime 应在隔离后的 HOME 下写清单；一份都没写说明启动任务没跑完"
        for manifest in written:
            assert home in manifest.parents, manifest
            text = manifest.read_text(encoding="utf-8")
            assert str(home) in text, f"清单里的 host 路径应指向隔离目录：{text[:200]}"
    finally:
        sc.stop_sidecar(proc)

    after = _snapshot()
    assert before == after, "用户真实的浏览器清单被改写了"
    tail = err_log.read_text(encoding="utf-8", errors="replace")[-1500:]
    assert "Traceback" not in tail, tail


@pytest.mark.skipif(not RUNTIME_BIN.exists(), reason="packaged runtime not built")
def test_hand_built_env_sidecar_does_not_start_the_default_playwright_mcp(tmp_path: Path):
    """自建 env 起的 sidecar 不得拉起默认的 Playwright MCP（联网 npx + 无头 Chrome）。

    保护的行为：测试数据目录里没有 MCP 配置时，守卫在启动前写入空服务列表，首启布局
    （只在配置缺失/为空时种入默认）因此不会把 Playwright 种回去。

    完成信号：落盘的 ``mcp/mcp.json``（首启布局在 health 之前跑，确定性）与
    ``/api/mcp`` 报告的服务列表（空配置下恒为空）。不数进程、不用固定睡眠。
    """
    home = tmp_path / "home"
    home.mkdir()
    port = _free_port()
    # 故意沿用漏网测试的写法：只换 GINNO_HOME，HOME 继承真实值（守卫负责兜底）。
    env = dict(os.environ, GINNO_HOME=str(home), GINNO_RUNTIME_PORT=str(port))

    err_log = tmp_path / "sidecar.err"
    with err_log.open("wb") as err:
        proc = sc.spawn_sidecar(str(RUNTIME_BIN), env, err=err)
    try:
        _wait_health(port)
        cfg = home / "mcp" / "mcp.json"
        text = cfg.read_text(encoding="utf-8")
        assert json.loads(text) == {"mcpServers": {}}, f"首启布局把默认 MCP 种回了测试数据目录：{text[:300]}"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mcp", timeout=5) as r:
            servers = json.load(r)["servers"]
        assert servers == [], f"不应有任何 MCP 服务被拉起：{servers}"
    finally:
        sc.stop_sidecar(proc)
