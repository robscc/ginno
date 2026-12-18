"""真实 PyInstaller bundle：父会话撤销目录，继承该目录的子代理会话在途回合立即收紧。

与 ``test_packaged_session_scope_revoke.py``（同一会话内撤销）互补：这里撤销的是
**父会话**（与子代理会话不同的 session_id），验证的是继承链上的级联——
``tools/session_scope.py`` 的授权版本 + ``api/sessions/relations.py`` 的子代理级联。

剧本（GINNO_FAKE_LLM，无需密钥；回合跑在**子代理会话**上）：
  1. read_file(<docs>/secret.txt)        → 读到内容（正向对照：子代理继承了父目录）
  2. bash：等待触发文件 → 真实 PUT 撤销**父会话**的目录 → 打印响应
  3. read_file(<docs>/secret.txt)        → [error]（子会话同一回合的旧闭包按最新授权收紧）
  4. 文本收尾
随后重启 sidecar（同一 GINNO_HOME），GET 子会话 context 仍为空（落盘 meta 已收紧）。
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


def _settings(home: Path) -> None:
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


def _spawn(home: Path, port: int, extra: dict, err_log: Path):
    if RUNTIME_MODE == "source":
        return iso.spawn_isolated(home, ["uv", "run", "--no-sync", "ginno-runtime"], port=port,
                                  extra_env=extra, err_log=err_log, cwd=str(_REPO))
    return iso.spawn_isolated(home, str(RUNTIME_BIN), port=port, extra_env=extra, err_log=err_log)


@pytest.mark.timeout(240)
def test_packaged_parent_revoke_tightens_subagent_inherited_dir(tmp_path):
    if not RUNTIME_BIN.is_file():
        pytest.skip("packaged runtime bundle not built (run `make runtime`)")
    home = tmp_path / "home"
    home.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "secret.txt").write_text("granted-content\n", encoding="utf-8")
    trigger = tmp_path / "revoke-done"
    script_path = tmp_path / "scripts.json"
    port = _free_port()
    _settings(home)

    # bash 原文：等触发文件（内容=父会话 id）→ 真实 PUT 撤销父会话目录 → 打印响应。
    bash_cmd = (
        f"while [ ! -f {trigger} ]; do sleep 0.1; done; "
        f"python3 -c \"import urllib.request;"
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
    extra = {"GINNO_FAKE_LLM": "1", "GINNO_FAKE_LLM_SCRIPTS": str(script_path)}

    sidecar = _spawn(home, port, extra, tmp_path / "sidecar-stderr.log")
    try:
        iso.wait_health(sidecar.proc, port, sidecar.err_log, timeout_s=90)
        folder = _api(port, "POST", "/api/folders", {"path": str(docs), "access": "rw"})["folder"]
        parent = _api(port, "POST", "/api/sessions", {
            "project_slug": "inherit", "workspace": "", "title": "parent", "type": "chat",
            "context_folders": [folder["id"]],
        })["id"]
        # 与 subagent_scheduler.spawn 同一条创建路径（create_session：type=subagent +
        # parent_session_id + 继承父目录）。
        child = _api(port, "POST", "/api/sessions", {
            "project_slug": "inherit", "workspace": "", "title": "child", "type": "subagent",
            "context_folders": [folder["id"]], "parent_session_id": parent,
        })["id"]
        assert child != parent
        assert _api(port, "GET", f"/api/sessions/{child}/context")["session"]["context_folders"] == [folder["id"]]

        events = _run_turn(port, child, parent, trigger)
        ends = [e.get("data") if isinstance(e.get("data"), dict) else e for e in events if e.get("event") == "tool.end"]
        assert len(ends) == 3, json.dumps(ends, ensure_ascii=False)[:4000]
        assert "granted-content" in ends[0].get("content", ""), ends[0]
        put = ends[1]["content"]
        assert '"ok": true' in put or '"ok":true' in put, put
        assert '"applied": true' in put.replace(" ", "") or '"applied":true' in put.replace(" ", ""), put
        assert "[error]" in ends[2]["content"] and "revoked" in ends[2]["content"], ends[2]

        # 服务端视角：父与子的授权都已撤销。
        for sid in (parent, child):
            ctx = _api(port, "GET", f"/api/sessions/{sid}/context")
            assert ctx["session"]["context_folders"] == [] and ctx["context_dirs"] == [], (sid, ctx)
        index = json.loads((home / "projects" / "inherit" / "sessions" / "_index.json").read_text())
        row = next(m for m in index if m.get("id") == child)
        assert row["context_folders"] == [] and row["inherited_context_folders"] == []
        sidecar.stop()

        # --- 重启：新进程只凭落盘 meta 恢复，子会话仍无挂载。 ---
        port2 = _free_port()
        sidecar = _spawn(home, port2, extra, tmp_path / "sidecar-stderr-2.log")
        iso.wait_health(sidecar.proc, port2, sidecar.err_log, timeout_s=90)
        for sid in (parent, child):
            ctx = _api(port2, "GET", f"/api/sessions/{sid}/context")
            assert ctx["session"]["context_folders"] == [] and ctx["context_dirs"] == [], (sid, ctx)
    finally:
        sidecar.stop()


def _turn_tool_ends(port: int, sid: str, turn_id: str, steps: list[dict]) -> list[dict]:
    """在 ``sid`` 上跑一个固定剧本的回合，返回 tool.end 的内容列表（断言实际读写结果，
    不只看 metadata）。"""
    import asyncio

    import websockets

    events: list[dict] = []

    async def main() -> None:
        async with websockets.connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", max_size=None) as ws:
            await ws.send(json.dumps({"type": "invoke", "message": turn_id, "turn_id": turn_id}))
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1.0, deadline - time.monotonic()))
                ev = json.loads(raw)
                events.append(ev)
                if ev.get("event") == "error":
                    raise AssertionError(ev)
                if ev.get("event") == "message.end":
                    return
        raise AssertionError(f"turn did not finish; last events: {events[-3:]}")

    asyncio.run(main())
    ends = [e.get("data") if isinstance(e.get("data"), dict) else e for e in events if e.get("event") == "tool.end"]
    assert len(ends) == len(steps), json.dumps(ends, ensure_ascii=False)[:4000]
    return [str(e.get("content", "")) for e in ends]


def _write_scripts(script_path: Path, steps: list[tuple[str, dict]]) -> None:
    script_path.write_text(json.dumps(
        [{"content": "", "tool_calls": [{"name": n, "args": a}]} for n, a in steps]
        + [{"content": "done", "tool_calls": []}]), encoding="utf-8")


@pytest.mark.timeout(300)
def test_packaged_revoked_dir_stays_denied_after_restart_until_regranted(tmp_path):
    """撤销后**重启** sidecar：新进程按落盘 meta（挂载为空）重建工具，对合成文件的实际
    read_file / write_file 仍必须拒绝；对该会话重新明确授予后，读写恢复（正向对照）。"""
    if not RUNTIME_BIN.is_file():
        pytest.skip("packaged runtime bundle not built (run `make runtime`)")
    home = tmp_path / "home"
    home.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    secret, new_file = docs / "secret.txt", docs / "after-restart.txt"
    secret.write_text("granted-content\n", encoding="utf-8")
    script_path = tmp_path / "scripts.json"
    extra = {"GINNO_FAKE_LLM": "1", "GINNO_FAKE_LLM_SCRIPTS": str(script_path)}
    read = ("read_file", {"path": str(secret)})
    write = ("write_file", {"path": str(new_file), "content": "written-after-restart"})
    # 每个新进程从文件头读剧本：每个会话在各自进程里只跑一个 [read, write] 回合。
    _write_scripts(script_path, [read, write])

    def spawn(tag: str):
        sidecar = _spawn(home, iso.free_port(), extra, tmp_path / f"sidecar-{tag}.log")
        iso.wait_health(sidecar.proc, sidecar.port, sidecar.err_log, timeout_s=90)
        return sidecar

    sidecar = spawn("1")
    try:
        folder = _api(sidecar.port, "POST", "/api/folders", {"path": str(docs), "access": "rw"})["folder"]
        parent = _api(sidecar.port, "POST", "/api/sessions", {
            "project_slug": "inherit", "workspace": "", "title": "parent", "type": "chat",
            "context_folders": [folder["id"]],
        })["id"]
        child = _api(sidecar.port, "POST", "/api/sessions", {
            "project_slug": "inherit", "workspace": "", "title": "child", "type": "subagent",
            "context_folders": [folder["id"]], "parent_session_id": parent,
        })["id"]
        # 授予态正向对照：重启前的回合读得到、写得了。
        out = _turn_tool_ends(sidecar.port, child, "granted", [read, write])
        assert "granted-content" in out[0], out
        assert str(new_file) in out[1] and "wrote" in out[1] and "[error]" not in out[1], out
        assert new_file.read_text(encoding="utf-8") == "written-after-restart"
        new_file.unlink()
        # 真实 REST 撤销父会话目录 → 级联子会话。
        res = _api(sidecar.port, "PUT", f"/api/sessions/{parent}/context", {"folder_ids": []})
        assert res["ok"] is True and [c["session_id"] for c in res["cascade"]] == [child], res
        sidecar.stop()

        # --- 真实重启：新进程，只剩落盘 meta。---
        sidecar = spawn("2")
        ctx = _api(sidecar.port, "GET", f"/api/sessions/{child}/context")
        assert ctx["session"]["context_folders"] == [] and ctx["context_dirs"] == [], ctx
        out = _turn_tool_ends(sidecar.port, child, "revoked-after-restart", [read, write])
        assert "[error]" in out[0] and "revoked" in out[0] and "granted-content" not in out[0], out
        assert "[error]" in out[1] and "revoked" in out[1], out
        assert secret.read_text(encoding="utf-8") == "granted-content\n"  # 文件原样
        assert not new_file.exists()  # 写入确实没有落盘
        # 父会话同样拒绝。
        out = _turn_tool_ends(sidecar.port, parent, "revoked-after-restart", [read, write])
        assert "[error]" in out[0] and "revoked" in out[0], out
        assert "[error]" in out[1] and "revoked" in out[1], out
        assert not new_file.exists()
        sidecar.stop()

        sidecar.stop()

        # --- 重新明确授予（对该子会话）→ 正向对照：读写恢复。---
        sidecar = spawn("3")
        assert _api(sidecar.port, "PUT", f"/api/sessions/{child}/context", {"folder_ids": [folder["id"]]})["ok"]
        out = _turn_tool_ends(sidecar.port, child, "regranted", [read, write])
        assert "granted-content" in out[0] and "[error]" not in out[0], out
        assert "wrote" in out[1] and "[error]" not in out[1], out
        assert new_file.read_text(encoding="utf-8") == "written-after-restart"
    finally:
        sidecar.stop()


def _run_turn(port: int, child: str, parent: str, trigger: Path) -> list[dict]:
    """在子代理会话上跑一个回合：第一个 tool.end 到达后撤销**父会话**，再放行 bash。"""
    import asyncio

    import websockets

    events: list[dict] = []
    revoked = False

    async def main() -> None:
        nonlocal revoked
        async with websockets.connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{child}", max_size=None) as ws:
            await ws.send(json.dumps({"type": "invoke", "message": "read, parent revoke, read again",
                                      "turn_id": "inherit-revoke"}))
            deadline = time.monotonic() + 150
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1.0, deadline - time.monotonic()))
                ev = json.loads(raw)
                events.append(ev)
                name = ev.get("event")
                if name == "error":
                    raise AssertionError(ev)
                if name == "tool.end" and not revoked:
                    res = _api(port, "PUT", f"/api/sessions/{parent}/context", {"folder_ids": []})
                    assert res.get("ok") is True and res.get("applied") is True, res
                    assert [c["session_id"] for c in res.get("cascade") or []] == [child], res
                    trigger.write_text(parent, encoding="utf-8")
                    revoked = True
                if name == "message.end":
                    return
        raise AssertionError(f"turn did not finish; last events: {events[-3:]}")

    asyncio.run(main())
    return events
