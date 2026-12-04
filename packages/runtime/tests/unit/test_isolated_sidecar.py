"""打包 sidecar 隔离夹具的契约测试（不依赖 dist bundle，全部用假进程/假端口）。

保护的行为（SPEC.md §三）：
1. 子进程的 HOME 与 GINNO_HOME 同指临时目录——install_host() 等 ~/ 展开的写入
   不再落到真实用户目录；
2. 端口向内核要，不硬编码、不 skip；
3. 子进程早退时 wait_health 立即失败并带 stderr 末尾，而不是耗完超时后只说「未就绪」。
"""

from __future__ import annotations

import contextlib
import http.server
import json
import socket
from pathlib import Path
import subprocess
import sys
import threading
import time

import _isolated_sidecar as iso
import pytest

pytestmark = pytest.mark.unit


# ---------- env 隔离 ----------

def test_env_points_home_and_ginno_home_at_same_tmpdir(tmp_path):
    env = iso.build_isolated_env(tmp_path, 4321, base_env={"PATH": "/bin"})
    assert env["HOME"] == str(tmp_path)
    assert env["GINNO_HOME"] == str(tmp_path)
    assert env["GINNO_RUNTIME_PORT"] == "4321"


def test_env_strips_inherited_ginno_variables_and_keeps_the_rest(tmp_path):
    base = {
        "PATH": "/usr/bin",
        "HTTP_PROXY": "http://127.0.0.1:7890",
        # 桌面壳注入的真实 broker / 上一轮残留：不得泄漏进测试 sidecar
        "GINNO_MOD_BROKER_SOCK": "/real/sock",
        "GINNO_MOD_BROKER_TOKEN": "real-token",
        "GINNO_FAKE_LLM": "1",
        # 借用方经 os.environ 传给假模型的剧本：是输入，必须透传
        "GINNO_FAKE_LLM_SCRIPTS": "/tmp/scripts.json",
        "HOME": "/Users/real-user",
    }
    env = iso.build_isolated_env(tmp_path, 4321, base_env=base)
    assert env["PATH"] == "/usr/bin"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HOME"] == str(tmp_path), "继承的 HOME 必须被覆盖"
    assert "GINNO_MOD_BROKER_SOCK" not in env and "GINNO_MOD_BROKER_TOKEN" not in env
    assert "GINNO_FAKE_LLM" not in env, "上一轮的开关不得泄漏（只由 extra_env 显式给出）"
    assert env["GINNO_FAKE_LLM_SCRIPTS"] == "/tmp/scripts.json", "剧本变量必须透传给假模型"
    ginno_keys = {k for k in env if k.startswith("GINNO_")}
    assert ginno_keys == {"GINNO_HOME", "GINNO_RUNTIME_PORT", "GINNO_FAKE_LLM_SCRIPTS"}


def test_env_extra_env_is_applied_last(tmp_path):
    env = iso.build_isolated_env(
        tmp_path, 4321, base_env={"PATH": "/bin"},
        extra_env={"GINNO_FAKE_LLM": "1", "NO_PROXY": "127.0.0.1"},
    )
    assert env["GINNO_FAKE_LLM"] == "1"
    assert env["NO_PROXY"] == "127.0.0.1"
    assert env["GINNO_RUNTIME_PORT"] == "4321"


def test_env_defaults_to_current_process_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("GINNO_LEAKED_FROM_SHELL", "x")
    monkeypatch.setenv("E2E_PROBE_PATH_TOKEN", "kept")
    env = iso.build_isolated_env(tmp_path, 4321)
    assert "GINNO_LEAKED_FROM_SHELL" not in env
    assert env["E2E_PROBE_PATH_TOKEN"] == "kept"


# ---------- 端口 ----------

def test_free_port_is_bindable_and_not_a_reserved_one():
    port = iso.free_port()
    assert isinstance(port, int) and port not in iso._RESERVED_PORTS
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))  # 刚拿到的口必须真的空闲


def test_free_port_asks_kernel_for_ephemeral_port(monkeypatch):
    """端口只能来自 bind(…, 0) → getsockname：钉住调用形状，杜绝退回硬编码。"""
    calls = []

    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def bind(self, addr):
            calls.append(addr)

        def getsockname(self):
            return ("127.0.0.1", 52341)

    monkeypatch.setattr(iso.socket, "socket", lambda: FakeSocket())
    assert iso.free_port() == 52341
    assert calls == [("127.0.0.1", 0)]


def test_free_port_twice_while_first_is_held_gives_distinct_ports():
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        first = held.getsockname()[1]
        assert iso.free_port() != first


# ---------- wait_health：假进程 + 假时钟 ----------

class _FakeProc:
    def __init__(self, exit_code):
        self._exit_code = exit_code
        self.poll_calls = 0

    def poll(self):
        self.poll_calls += 1
        return self._exit_code


class _FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps += 1
        self.now += s


def test_wait_health_early_exit_fails_immediately_with_stderr_tail(tmp_path, monkeypatch):
    log = tmp_path / "stderr.log"
    log.write_text("x" * 5000 + "\nFATAL: port bind refused\n")
    clock = _FakeClock()
    monkeypatch.setattr(iso, "_is_healthy", lambda port: (_ for _ in ()).throw(OSError("refused")))

    proc = _FakeProc(exit_code=3)
    with pytest.raises(iso.SidecarNotReady) as ei:
        iso.wait_health(proc, 8899, log, timeout_s=60, monotonic=clock.monotonic, sleep=clock.sleep)
    msg = str(ei.value)
    assert "exited early" in msg and "exit=3" in msg and ":8899" in msg
    assert "FATAL: port bind refused" in msg
    assert len(msg.split("--- stderr tail ---\n", 1)[1]) == iso.STDERR_TAIL_CHARS, "只附末尾 4000 字"
    assert clock.sleeps == 0, "早退必须立即失败，不耗超时"


def test_wait_health_timeout_reports_not_ready_with_stderr_tail(tmp_path, monkeypatch):
    log = tmp_path / "stderr.log"
    log.write_bytes("启动中…卡住".encode("utf-8"))
    clock = _FakeClock()
    monkeypatch.setattr(iso, "_is_healthy", lambda port: (_ for _ in ()).throw(OSError("refused")))

    with pytest.raises(iso.SidecarNotReady) as ei:
        iso.wait_health(_FakeProc(None), 9000, log, timeout_s=2, interval_s=0.5,
                        monotonic=clock.monotonic, sleep=clock.sleep)
    assert "did not become healthy in 2s (exit=None)" in str(ei.value)
    assert "启动中…卡住" in str(ei.value)
    assert clock.sleeps == 4


def test_wait_health_succeeds_once_health_ok(tmp_path, monkeypatch):
    clock = _FakeClock()
    attempts = []

    def flaky(port):
        attempts.append(port)
        if len(attempts) < 3:
            raise OSError("not yet")
        return True

    monkeypatch.setattr(iso, "_is_healthy", flaky)
    iso.wait_health(_FakeProc(None), 9001, None, timeout_s=5, interval_s=0.4,
                    monotonic=clock.monotonic, sleep=clock.sleep)
    assert attempts == [9001, 9001, 9001]
    assert clock.now == pytest.approx(0.8)


# ---------- wait_health：真 HTTP 边界（本机临时端口，假 sidecar） ----------

@contextlib.contextmanager
def _serve(handler):
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_wait_health_real_http_requires_200_and_ok_true():
    class H(http.server.BaseHTTPRequestHandler):
        status, body = 200, {"ok": False}
        hits = 0

        def do_GET(self):
            H.hits += 1
            if H.hits >= 2:
                H.status, H.body = 200, {"ok": True}
            data = json.dumps(H.body).encode()
            self.send_response(H.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    with _serve(H) as port:
        iso.wait_health(_FakeProc(None), port, None, timeout_s=5, interval_s=0.05)
    assert H.hits == 2


def test_wait_health_real_http_500_is_not_healthy_and_times_out():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    with _serve(H) as port:
        with pytest.raises(iso.SidecarNotReady, match="did not become healthy"):
            iso.wait_health(_FakeProc(None), port, None, timeout_s=0.2, interval_s=0.05)


# ---------- stderr_tail ----------

def test_stderr_tail_sources(tmp_path):
    big = tmp_path / "big.log"
    big.write_bytes(b"a" * 4500 + b"END")
    tail = iso.stderr_tail(big)
    assert tail.endswith("END") and len(tail) == iso.STDERR_TAIL_CHARS

    handle_log = tmp_path / "handle.log"
    handle_log.write_bytes(b"from-handle")
    with handle_log.open("r+b") as h:  # 可读句柄：从头读
        assert iso.stderr_tail(h) == "from-handle"
    # 调用方惯用的 "wb" 句柄不可读：给出可诊断的占位而不是二次抛错
    with handle_log.open("wb") as h:
        assert iso.stderr_tail(h) == "<stderr unavailable: read>"
    assert iso.stderr_tail(None) == "<no stderr captured>"
    assert "unavailable" in iso.stderr_tail(tmp_path / "missing.log")


# ---------- spawn_isolated：真起一个假 sidecar（shell 脚本，非 dist bundle） ----------

_FAKE_SIDECAR = f"""#!{sys.executable}
import json, os, sys, tempfile, time
from http.server import BaseHTTPRequestHandler, HTTPServer
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "exit":
    sys.stderr.write("fake sidecar: boom\\n")
    sys.stderr.flush()
    sys.exit(7)
dump = os.environ["FAKE_DUMP"]
# 安全网：只有当 HOME 与 GINNO_HOME 同指一个临时目录时，才模拟 install_host() 的写入。
# 否则说明隔离失效——此时必须拒绝写出。旧写法是往 ~/Library/.../app.ginno.connector.json
# 写端口，隔离一旦失效就等于截断改写用户真实的浏览器清单（2026-12-05 实际发生）。
home = os.path.realpath(os.environ["HOME"])
allowed = os.path.realpath(os.environ.get("FAKE_ALLOWED_ROOT") or tempfile.gettempdir())
if os.environ["HOME"] != os.environ["GINNO_HOME"] or not (home == allowed or home.startswith(allowed + os.sep)):
    sys.stderr.write("fake sidecar: REFUSED to write, HOME is not an isolated temp dir: " + home + "\\n")
    sys.stderr.flush()
    sys.exit(91)
# 按 HOME 展开写一个专用标记文件（不是任何真实清单的文件名），必须落在临时 HOME 里
native = os.path.expanduser("~/Library/Application Support/Google/Chrome/NativeMessagingHosts")
os.makedirs(native, exist_ok=True)
with open(os.path.join(native, "ginno-e2e-home-probe.txt"), "w") as probe:
    probe.write(os.environ["GINNO_RUNTIME_PORT"])
with open(dump, "w") as f:
    json.dump({{"HOME": os.environ["HOME"], "GINNO_HOME": os.environ["GINNO_HOME"],
                "PORT": os.environ["GINNO_RUNTIME_PORT"],
                "BROKER": os.environ.get("GINNO_MOD_BROKER_SOCK"),
                "PATH": os.environ.get("PATH")}}, f)
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/health":
            self.send_response(404); self.end_headers(); return
        b = json.dumps({{"ok": True}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers()
        self.wfile.write(b)
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(os.environ["GINNO_RUNTIME_PORT"])), H).serve_forever()
"""


def _fake_binary(tmp_path):
    bin_path = tmp_path / "fake-runtime"
    bin_path.write_text(_FAKE_SIDECAR)
    bin_path.chmod(0o700)
    return bin_path


def test_fake_sidecar_refuses_to_write_when_home_is_not_an_isolated_tempdir(tmp_path):
    """HOME 不是隔离的临时目录时，假 sidecar 必须以 91 退出且不落任何文件。

    回归：旧写法往 ~/Library/.../app.ginno.connector.json 写端口；隔离一失效（本用例用
    FAKE_ALLOWED_ROOT 模拟）就会截断改写用户真实的浏览器清单。现在拒绝写出，用例以
    带原因的 SidecarNotReady 失败，而不是留下副作用。
    """
    home = tmp_path / "home"
    home.mkdir()
    dump = tmp_path / "env-dump.json"
    sidecar = iso.spawn_isolated(
        home, _fake_binary(tmp_path),
        extra_env={"FAKE_DUMP": str(dump), "FAKE_ALLOWED_ROOT": str(tmp_path / "elsewhere")},
    )
    try:
        with pytest.raises(iso.SidecarNotReady, match="REFUSED to write"):
            sidecar.wait_health(timeout_s=15)
        assert sidecar.proc.poll() == 91
    finally:
        sidecar.stop()
    assert not (home / "Library").exists(), "拒绝路径上不得创建任何文件"
    assert not dump.exists(), "拒绝路径上不得写环境转储"


def test_spawn_isolated_child_sees_tmp_home_and_free_port(tmp_path, monkeypatch):
    monkeypatch.setenv("GINNO_MOD_BROKER_SOCK", "/real/broker.sock")
    dump = tmp_path / "env-dump.json"
    home = tmp_path / "home"
    home.mkdir()

    sidecar = iso.spawn_isolated(
        home, _fake_binary(tmp_path), extra_env={"FAKE_DUMP": str(dump)},
    )
    try:
        assert sidecar.port not in iso._RESERVED_PORTS
        assert sidecar.err_log == home / "_e2e_sidecar_stderr.log"
        sidecar.wait_health(timeout_s=15)
        seen = json.loads(dump.read_text())
    finally:
        sidecar.stop()

    assert seen["HOME"] == str(home) == seen["GINNO_HOME"], "子进程内 HOME 必须与 GINNO_HOME 同指临时目录"
    assert seen["PORT"] == str(sidecar.port)
    assert seen["BROKER"] is None, "桌面壳注入的 broker socket 不得泄漏"
    assert seen["PATH"], "PATH 等非 GINNO 变量照常继承"
    probe = home / "Library" / "Application Support" / "Google" / "Chrome" / "NativeMessagingHosts" / "ginno-e2e-home-probe.txt"
    assert probe.read_text() == str(sidecar.port), "按 ~/ 展开的写入必须落在临时 HOME"
    deadline = time.monotonic() + 10
    while sidecar.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sidecar.proc.poll() is not None, "stop() 必须真的结束子进程"


def test_spawn_isolated_early_crash_surfaces_stderr(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    dump = tmp_path / "unused.json"
    sidecar = iso.spawn_isolated(
        home, _fake_binary(tmp_path), extra_env={"FAKE_DUMP": str(dump), "FAKE_MODE": "exit"},
    )
    started = time.monotonic()
    try:
        with pytest.raises(iso.SidecarNotReady) as ei:
            sidecar.wait_health(timeout_s=30)
        assert "exited early" in str(ei.value) and "exit=7" in str(ei.value)
        assert "fake sidecar: boom" in str(ei.value)
    finally:
        sidecar.stop()
    assert time.monotonic() - started < 10, "早退不得等满超时"


def test_spawn_isolated_explicit_port_and_log(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "logs" / "stderr.log"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    sidecar = iso.spawn_isolated(
        home, _fake_binary(tmp_path), port=port, err_log=log,
        extra_env={"FAKE_DUMP": str(tmp_path / "d.json")},
    )
    try:
        sidecar.wait_health(timeout_s=15)
        assert sidecar.port == port and sidecar.base.endswith(f":{port}")
        assert sidecar.env["GINNO_RUNTIME_PORT"] == str(port)
    finally:
        sidecar.stop()
    assert log.exists()
    assert isinstance(sidecar.proc, subprocess.Popen)


def test_spawn_isolated_accepts_argv_list_and_cwd(tmp_path):
    """源码模式走 argv 列表（``uv run …``）+ cwd：这条路径同样被隔离。"""
    home = tmp_path / "home"
    home.mkdir()
    dump = tmp_path / "d.json"
    sidecar = iso.spawn_isolated(
        home, [sys.executable, str(_fake_binary(tmp_path))], cwd=tmp_path,
        extra_env={"FAKE_DUMP": str(dump)},
    )
    try:
        sidecar.wait_health(timeout_s=15)
        assert json.loads(dump.read_text())["HOME"] == str(home)
    finally:
        sidecar.stop()


# ---------------------------------------------------------------------------
# Root-fixture guard: the lifespan task ``browser_connector_setup`` rewrites the
# browser native-messaging manifests on EVERY test that goes through
# ``lifespan``. The autouse ``isolated_home`` fixture must redirect those
# targets into the test's temp dir, otherwise a test run repoints the user's
# installed browser connector at a temp dir that is deleted afterwards.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("os_name", ["Darwin", "Linux"])
def test_lifespan_never_writes_native_host_manifests_into_real_home(
    isolated_home, tmp_path, monkeypatch, os_name
) -> None:
    """走完整 lifespan（和 e2e 的 TestClient 同一条路径）后，真实用户主目录
    下的浏览器清单不得被创建或改写；清单必须落在该测试的临时目录里。"""
    import os
    import platform

    from ginno_runtime.browser import native_host as nh

    # install_host() picks _MAC_HOST_DIRS on Darwin and _LINUX_HOST_DIRS
    # elsewhere; cover both branches on every dev machine (CI is Linux).
    monkeypatch.setattr(platform, "system", lambda: os_name)
    real_home = os.environ["HOME"]
    real_targets = [
        Path(real_home) / "Library/Application Support/Google/Chrome/NativeMessagingHosts",
        Path(real_home) / "Library/Application Support/Chromium/NativeMessagingHosts",
        Path(real_home) / "Library/Application Support/Microsoft Edge/NativeMessagingHosts",
    ]
    before = {p: (p.stat().st_mtime_ns if p.exists() else None) for p in real_targets}

    # Same two steps the lifespan task ``browser_connector_setup`` runs:
    # materialize the companion extension (creates the host script that the
    # manifest points at — install_host is a no-op without it), then install.
    assert nh.materialize_extension(), "扩展物化失败会让 install_host 静默空跑"
    assert nh.install_host() is True, "install_host 应回写清单；返回 False 说明它空跑了"
    after = {p: (p.stat().st_mtime_ns if p.exists() else None) for p in real_targets}

    assert after == before, "install_host 改写了真实用户主目录下的浏览器清单"
    written = [p for p in tmp_path.rglob(f"{nh.HOST_NAME}.json")]
    assert written, f"[{os_name}] 清单应写进测试的临时目录（否则等于静默跳过了安装逻辑）"
    # 写入目标就是被重定向后的那组目录（Library/… on macOS, .config/… on Linux）。
    dirs = nh._MAC_HOST_DIRS if os_name == "Darwin" else nh._LINUX_HOST_DIRS
    assert {p.parent for p in written} == {d for d in dirs}, (os_name, written)
