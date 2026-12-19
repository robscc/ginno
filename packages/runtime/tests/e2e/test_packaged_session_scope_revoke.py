"""真实 PyInstaller bundle：回合进行中撤销目录授权，旧工具闭包立即收紧。

与 ``tests/unit/test_session_scope.py``（源码级、直接调 ``tool.func``）互补：
这里起 **dist/ginno-runtime** 打包 sidecar，走真实 WebSocket 回合 + 假模型剧本，
由测试在第一个 ``tool.end`` 之后通过真实 ``PUT /api/sessions/{id}/context`` 撤销，
同一回合里随后的 ``read_file`` 必须拿到 ``[error]``——证明修复进了 bundle，
而不只是源码可导入。

剧本（GINNO_FAKE_LLM，无需密钥）：
  1. read_file(<docs>/secret.txt)        → 读到内容（正向对照）
  2. bash：等待触发文件出现（测试此时已撤销）→ 打印 PUT 结果
  3. read_file(<docs>/secret.txt)        → [error]（旧闭包按最新授权收紧）
  4. 文本收尾
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.request
from pathlib import Path

import pytest

import _isolated_sidecar as iso

pytestmark = pytest.mark.e2e

_REPO = Path(__file__).resolve().parents[2]
RUNTIME_BIN = _REPO / "dist" / "ginno-runtime" / "ginno-runtime"
# GINNO_E2E_RUNTIME=source：起源码 sidecar（调试用）；缺省走打包 bundle。
RUNTIME_MODE = os.environ.get("GINNO_E2E_RUNTIME", "packaged").strip().lower()


def _api(port: int, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.timeout(180)
def test_packaged_in_flight_revoke_tightens_stale_tools(tmp_path):
    if not RUNTIME_BIN.is_file():
        pytest.skip("packaged runtime bundle not built (run `make runtime`)")
    real_home_projects = Path.home() / ".ginno" / "projects"
    before = {p.name for p in real_home_projects.iterdir()} if real_home_projects.is_dir() else set()

    home = tmp_path / "home"
    home.mkdir()
    # 被挂载的目录**不在** GINNO_HOME 内**（用户目录的常见形态）：撤销后的拒绝
    # 只能来自 session_scope 的显式撤销根，不依赖 home 黑名单。
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "secret.txt").write_text("granted-content\n", encoding="utf-8")
    trigger = tmp_path / "revoke-done"
    script_path = tmp_path / "scripts.json"
    port = _free_port()

    # bash 原文：等触发文件 → 真实 PUT 撤销 → 打印响应。python3 用系统解释器，
    # 不依赖 sidecar 的 venv。
    bash_cmd = (
        f"while [ ! -f {trigger} ]; do sleep 0.1; done; "
        f"python3 -c \"import urllib.request,json;"
        f"r=urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:{port}/api/sessions/'"
        f"+open('{trigger}').read().strip()+'/context',data=b'{{\\\"folder_ids\\\":[]}}',"
        f"method='PUT',headers={{'Content-Type':'application/json'}}),timeout=10);"
        f"print(r.read().decode())\""
    )
    secret = str(docs / "secret.txt")
    script_path.write_text(json.dumps([
        {"content": "", "tool_calls": [{"name": "read_file", "args": {"path": secret}}]},
        {"content": "", "tool_calls": [{"name": "bash", "args": {"command": bash_cmd, "timeout": 60}}]},
        {"content": "", "tool_calls": [{"name": "read_file", "args": {"path": secret}}]},
        {"content": "done", "tool_calls": []},
    ]), encoding="utf-8")

    (home / "settings.json").write_text(json.dumps({
        "default_provider": "custom", "bypass_permissions": True, "language": "en",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x",
                          "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t", "api_key": "k",
                       "base_url": "http://127.0.0.1:1", "model": "m", "max_tokens": 100,
                       "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []}, "hooks": {},
        "knowledge": {"enabled": False},
    }), encoding="utf-8")
    extra = {"GINNO_FAKE_LLM": "1", "GINNO_FAKE_LLM_SCRIPTS": str(script_path)}
    if RUNTIME_MODE == "source":
        sidecar = iso.spawn_isolated(home, ["uv", "run", "--no-sync", "ginno-runtime"], port=port,
                                     extra_env=extra, err_log=tmp_path / "sidecar-stderr.log", cwd=str(_REPO))
    else:
        sidecar = iso.spawn_isolated(home, str(RUNTIME_BIN), port=port, extra_env=extra,
                                     err_log=tmp_path / "sidecar-stderr.log")
    try:
        iso.wait_health(sidecar.proc, port, sidecar.err_log, timeout_s=90)
        health = _api(port, "GET", "/api/health")
        folder = _api(port, "POST", "/api/folders", {"path": str(docs), "access": "rw"})["folder"]
        created = _api(port, "POST", "/api/sessions", {
            "project_slug": "scope", "workspace": "", "title": "scope", "type": "chat",
            "context_folders": [folder["id"]],
        })
        sid = created["id"]

        # --- 诊断：打包环境的默认会话目录落在哪（真实 bundle、隔离 HOME）。 ---
        session_dir_expected = home / "projects" / "scope" / "sessions" / sid
        info = _api(port, "GET", f"/api/sessions/{sid}")
        ws_reported = str(info.get("workspace") or created.get("workspace") or "")
        assert ws_reported, info
        assert Path(ws_reported).resolve() == session_dir_expected.resolve(), (ws_reported, session_dir_expected)
        assert session_dir_expected.is_dir()
        # 隔离生效：没有写进真实 ~/.ginno/projects。
        after = {p.name for p in real_home_projects.iterdir()} if real_home_projects.is_dir() else set()
        assert "scope" not in (after - before)

        ctx = _api(port, "GET", f"/api/sessions/{sid}/context")
        assert ctx["session"]["context_folders"] == [folder["id"]], ctx

        events = _run_turn(port, sid, trigger)
        ends = [(e.get("data") if isinstance(e.get("data"), dict) else e) for e in events if e.get("event") == "tool.end"]
        assert len(ends) == 3, json.dumps([e for e in events if e.get("event") == "tool.end"], ensure_ascii=False)[:4000]
        assert "granted-content" in ends[0].get("content", ""), ends
        assert '"ok": true' in ends[1]["content"] or '"ok":true' in ends[1]["content"], ends[1]
        assert "[error]" in ends[2]["content"] and "revoked" in ends[2]["content"], ends[2]

        # 服务端视角：授权确实已撤销，且会话目录（工作区）本身仍可读。
        ctx = _api(port, "GET", f"/api/sessions/{sid}/context")
        assert ctx["session"]["context_folders"] == [] and ctx["context_dirs"] == [], ctx
        assert health.get("ok") is True
        # 日志里留下登记点（apply_session_context）。
        log = (home / "logs" / "sidecar.log")
        if log.is_file():
            assert "session_context" in log.read_text(encoding="utf-8", errors="replace")
    finally:
        sidecar.stop()


def _run_turn(port: int, sid: str, trigger: Path) -> list[dict]:
    """跑一个回合：第一个 tool.end 到达后由测试执行真实撤销，再放行 bash。"""
    import asyncio

    import websockets

    events: list[dict] = []
    revoked = False

    async def main() -> None:
        nonlocal revoked
        async with websockets.connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", max_size=None) as ws:
            await ws.send(json.dumps({"type": "invoke", "message": "read, revoke, read again", "turn_id": "scope-revoke"}))
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1.0, deadline - time.monotonic()))
                ev = json.loads(raw)
                events.append(ev)
                name = ev.get("event")
                if name == "error":
                    raise AssertionError(ev)
                if name == "tool.end" and not revoked:
                    # 真实撤销：与团队页 / 设置面板同一个 REST 面。
                    res = _api(port, "PUT", f"/api/sessions/{sid}/context", {"folder_ids": []})
                    assert res.get("ok") is True, res
                    trigger.write_text(sid, encoding="utf-8")
                    revoked = True
                if name == "message.end":
                    return
        raise AssertionError(f"turn did not finish; last events: {events[-3:]}")

    asyncio.run(main())
    return events
