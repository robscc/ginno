"""Packaged-UI e2e: digest 文件传递 tip 渲染（CLAUDE.md 红线：前端交互改动
必须配 packaged UI 用例）。

通过 steer 注入一个 via_file 的 <ginno_worker_result kind="digest"> 信封
（live steer.absorbed 与历史重放共用 foldSubagentResultBlocks），断言折出的
员工回传卡显示「通过文件传递」tip + 文件位置。用 bash sleep 制造运行窗，
运行中 composer 发送即 steer。
"""

import os
import socket
import time
import urllib.request
from pathlib import Path

import _sidecar as sc
import pytest
from playwright.sync_api import expect

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
PORT = 8904

ENVELOPE = (
    '<ginno_worker_result session="worker-x" from="测试员工" status="running" '
    'goal="进度" kind="digest" via_file="1" file="/tmp/ginno-digests/digest-x.md">'
    '[running] 这是一段完整的进度内容，通过文件传递，不应被截断。'
    '</ginno_worker_result>'
)


def _port_open(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _wait_health(port: int, timeout: float = 40) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"sidecar on :{port} did not become healthy")


def _settings() -> dict:
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": "zh-CN",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x", "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "openai": {"enabled": False, "protocol": "openai", "api_key": "", "default_model": "x", "base_url": "", "org_id": "", "max_tokens": 1},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t", "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m", "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def _api(port: int, path: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data,
        headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


# ── 会话 WS 帧捕获 ──────────────────────────────────────────────────────────
# 页面脚本运行前包一层 WebSocket，只记录目标会话 socket 的服务端事件帧
# （只收 isTrusted 的真服务端帧，忽略测试自己 dispatch 的合成事件）。
_CAPTURE = """
(() => {
  window.__digestFrames = [];
  const Original = window.WebSocket;
  window.WebSocket = class extends Original {
    constructor(...args) {
      super(...args);
      this.addEventListener('message', (event) => {
        if (!event.isTrusted) return;
        let frame; try { frame = JSON.parse(event.data); } catch { return; }
        if (frame && frame.event) window.__digestFrames.push(frame);
      });
    }
  };
})();
"""
_WAIT_FRAME = """({ event, name, turn }) => (window.__digestFrames || []).some(f =>
  f.event === event && (name == null || f.name === name) && (turn == null || f.turn_id === turn))"""
_DUMP_FRAMES = """() => (window.__digestFrames || []).map(f => ({
  event: f.event, name: f.name ?? null, id: f.id ?? null, turn: f.turn_id ?? null,
  steer: f.steer_id ?? null}))"""
# 运行窗判定（页面内执行；fs 为 _DUMP_FRAMES 形状）：唯一一次 steer.accepted
# 落在 bash 的 tool.start 与其 tool.end（按 id 配对）之间，之后才 absorb。
_STEER_IN_RUNNING_WINDOW = """() => {
  const fs = window.__digestFrames || [];
  const start = fs.findIndex(f => f.event === 'tool.start' && f.name === 'bash');
  if (start < 0) return false;
  const toolId = fs[start].id;
  const end = fs.findIndex((f, i) => i > start && f.event === 'tool.end' && f.id === toolId);
  if (end < 0) return false;
  const accepted = fs.map((f, i) => [f, i]).filter(([f]) => f.event === 'steer.accepted').map(([, i]) => i);
  const absorbed = fs.map((f, i) => [f, i]).filter(([f]) => f.event === 'steer.absorbed').map(([, i]) => i);
  return accepted.length === 1 && absorbed.length === 1 && start < accepted[0] < end && absorbed[0] > end;
}"""


def _capture_session_frames(page, sid: str) -> None:
    del sid  # 帧不带会话归属；本用例一页一会话，全部 socket 同属 sid
    page.add_init_script(_CAPTURE)


def _steer_in_running_window(frames: list[dict]) -> bool:
    """Python 侧复算（断言失败信息里打印帧序列，便于定位）。"""
    start = next((i for i, f in enumerate(frames) if f["event"] == "tool.start" and f["name"] == "bash"), None)
    if start is None:
        return False
    tool_id = frames[start]["id"]
    end = next((i for i, f in enumerate(frames) if i > start and f["event"] == "tool.end" and f["id"] == tool_id), None)
    accepted = [i for i, f in enumerate(frames) if f["event"] == "steer.accepted"]
    absorbed = [i for i, f in enumerate(frames) if f["event"] == "steer.absorbed"]
    return (
        end is not None
        and len(accepted) == 1 and len(absorbed) == 1
        and start < accepted[0] < end < absorbed[0]
    )


def test_packaged_ui_digest_via_file_tip(tmp_path):
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    if _port_open(PORT):
        pytest.skip(f"port {PORT} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))
    # 剧本：先调 bash sleep 3（制造运行窗供 steer），再收尾文本。
    scripts = tmp_path / "scripts.json"
    scripts.write_text(json.dumps([
        {"content": "", "tool_calls": [{"name": "bash", "args": {"command": "sleep 3"}}]},
        {"content": "收尾"},
    ]))

    env = dict(
        os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1",
        GINNO_FAKE_LLM_SCRIPTS=str(scripts), GINNO_RUNTIME_PORT=str(PORT),
    )
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(PORT)
        sess = _api(PORT, "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Digest Tip E2E",
        })
        sid = sess.get("session_id") or sess.get("id")
        assert sid, sess

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            _capture_session_frames(page, sid)
            page.goto(f"http://127.0.0.1:{PORT}/", wait_until="load")
            page.get_by_text("Digest Tip E2E", exact=False).first.wait_for(timeout=15000)
            page.get_by_text("Digest Tip E2E", exact=False).first.click()
            ta = page.locator("textarea").first
            expect(ta).to_be_enabled()
            ta.fill("开始")
            ta.press("Enter")
            # 运行窗内发送：以服务端事件为准——bash 的 tool.start 已到 =
            # 工具正在执行；此时发送才是 steer（turn 结束后发送会被
            # 客户端回退成 invoke 新 turn，同样折卡但没走到运行中分支）。
            page.wait_for_function(_WAIT_FRAME, arg={"event": "tool.start", "name": "bash"}, timeout=15000)
            ta.fill(ENVELOPE)
            ta.press("Enter")
            tip = page.locator('[data-testid="digest-via-file-tip"]')
            expect(tip).to_be_visible(timeout=12000)
            assert "/tmp/ginno-digests/digest-x.md" in tip.inner_text()
            assert "通过文件传递" in tip.inner_text()
            # steer 确实发生在运行窗内（两条独立证据）：
            # ① WS 序列：steer.accepted 位于 bash 的 tool.start 与 tool.end
            #    之间，steer.absorbed 紧随其后且 turn 未结束；
            # ② 持久化：history 里信封落在首个 turn 的气泡内、带 steerId。
            page.wait_for_function(_STEER_IN_RUNNING_WINDOW, timeout=15000)
            frames = page.evaluate(_DUMP_FRAMES)
            assert _steer_in_running_window(frames), frames
            page.wait_for_function(_WAIT_FRAME, arg={"event": "message.end"}, timeout=15000)
            history = _api(PORT, f"/api/sessions/{sid}/history")
            steer_blocks = [
                b for m in history["messages"] for b in m["blocks"]
                if b.get("kind") == "steer"
            ]
            assert len(steer_blocks) == 1, steer_blocks
            assert steer_blocks[0].get("steerId"), steer_blocks[0]
            first_turn = next(m for m in history["messages"] if m["role"] == "assistant")
            assert any(b.get("kind") == "steer" for b in first_turn["blocks"]), first_turn
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()