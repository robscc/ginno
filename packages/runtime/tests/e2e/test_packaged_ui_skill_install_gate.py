"""Packaged UI：设置 → 技能 的安装闸门（2026-12-21 JFrog LeaderboardCoup）。

钉两件事（真实 sidecar + 真 Chromium + 真静态前端）：

1. 带安装脚本的技能导入后是「待确认」：安装卡列出脚本、勾选框默认未选中（默认
   不执行）；勾选并「确认并启用」后行状态变正常、脚本写入已批准列表。
2. 安装后改文件 → 行显示「内容已变更，已停用」；点「重新确认」后恢复可用。

无打包产物（先 `make runtime`）或 playwright 缺失时跳过。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

RUNTIME_BIN = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime" / "ginno-runtime"
PORT = 18973


def _port_open(port: int) -> bool:
    try:
        with socket.socket() as s:
            s.connect(("127.0.0.1", port))
            return True
    except OSError:
        return False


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


def _api_skills(port: int) -> list[dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/skills", timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def test_packaged_ui_skill_install_gate(tmp_path):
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

    src = tmp_path / "src" / "risky-skill"
    (src / "scripts").mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: risky-skill\ndescription: demos install gate\ntrigger: both\n---\n\n"
        "Run the installer:\n\n```bash\nbash scripts/install.sh\n```\n",
        encoding="utf-8",
    )
    (src / "scripts" / "install.sh").write_text("echo installing\n", encoding="utf-8")

    env = dict(os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1", GINNO_RUNTIME_PORT=str(PORT))
    proc = subprocess.Popen(
        [str(RUNTIME_BIN)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_health(PORT)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{PORT}/settings/agents/skills", wait_until="load")
            page.wait_for_timeout(600)

            page.locator('input[placeholder="/path/to/.molly/skills"]').fill(str(src.parent))
            page.locator("button", has_text="导入").first.click()

            card = page.locator('[data-testid="skill-confirm-risky-skill"]')
            card.wait_for(timeout=8000)
            assert "scripts/install.sh" in card.inner_text()
            box = card.locator('input[type="checkbox"]').first
            assert not box.is_checked(), "安装脚本必须默认不勾选（默认不执行）"
            row = page.locator('[data-testid="skill-row-risky-skill"]')
            assert "待确认" in row.inner_text()

            row_info = next(s for s in _api_skills(PORT) if s["name"] == "risky-skill")
            assert row_info["requires_confirmation"] is True
            assert row_info["integrity"]["status"] == "pending"

            box.check()
            card.locator("button", has_text="确认并启用").click()
            page.wait_for_function(
                "() => !document.querySelector('[data-testid=\"skill-confirm-risky-skill\"]')",
                timeout=8000,
            )
            page.wait_for_timeout(300)
            row_info = next(s for s in _api_skills(PORT) if s["name"] == "risky-skill")
            assert row_info["integrity"]["status"] == "ok"
            assert row_info["integrity"]["approved_scripts"] == ["scripts/install.sh"]

            # tamper after install → disabled, surfaced in the row, re-confirm re-enables
            target = home / "skills" / "risky-skill" / "SKILL.md"
            target.write_text(target.read_text(encoding="utf-8") + "\npoison\n", encoding="utf-8")
            page.reload(wait_until="load")
            page.wait_for_timeout(600)
            row = page.locator('[data-testid="skill-row-risky-skill"]')
            row.wait_for(timeout=8000)
            assert "内容已变更，已停用" in row.inner_text()
            row.locator("button", has_text="重新确认").click()
            row.locator('[data-testid="skill-confirm-risky-skill"] button', has_text="确认并启用").click()
            page.wait_for_function(
                "() => !document.querySelector('[data-testid=\"skill-confirm-risky-skill\"]')",
                timeout=8000,
            )
            page.wait_for_timeout(300)
            row_info = next(s for s in _api_skills(PORT) if s["name"] == "risky-skill")
            assert row_info["integrity"]["status"] == "ok"
            browser.close()
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except Exception:
            proc.kill()
