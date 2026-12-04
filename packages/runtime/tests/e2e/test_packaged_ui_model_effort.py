"""Packaged-UI e2e: 模型 chip 菜单的思考档位选择（一次点击即生效、不回弹）。

2026-11-14 用户反馈「在输入框调整思考难度要调整两次才能调整到位」。根因：
ModelChipMenu 难度档 onClick 旧实现分别调 pickModel + pickThinking，两条并发
PATCH 各自用完整 r.session 覆盖本地状态——模型 PATCH 的应答带着服务端处理它
那一刻的旧 thinking_effort，晚到就把乐观更新的新档位冲回旧值（读作「没生效」），
第二次点（服务端已存住新值）才到位。修复 = 合并成单条原子 PATCH
（pickModelAndThinking：provider+model+thinking_effort 一次下发）。

本用例与 test_packaged_ui_mention.py 同基建（dist sidecar + fake LLM + 真实
Chromium），断言修复后的确定性终态：
1. 打开模型 chip 菜单 → 行尾箭头内联展开思考档位（手风琴，#134）
2. 点一次 "High · deep" → chip 角标出现 locale 无关的 "HI"，且等待异步沉降后
   **不回弹**（旧竞态会在模型 PATCH 应答到达时把角标冲掉）
3. 服务端 session.thinking_effort 持久化为 "high"
4. 重开菜单 → "High · deep" 档仍呈选中态（violet 高亮）
"""

import os
import re
import socket
import time
from pathlib import Path

import _sidecar as sc
import pytest

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
PORT = 8898
# 测试用模型名（足够独特，便于 chip / 菜单行定位）
MODEL = "effort-test-model"
# chip 角标缩写 locale 无关（ModelChipMenu.EFFORT_BADGE）：high→"HI"
# en locale 下难度档 label（messages/en/chat.json model.thinkingHigh）
HIGH_LABEL = "High · deep"
# en locale 下 chip button 的 title（model.switchTitle）前缀，用于稳锚 chip
CHIP_TITLE_FRAG = "Switch this session"
# 行尾展开箭头的 title（model.thinkingTitle）
ARROW_TITLE = "Thinking"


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
    import urllib.request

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
    # 与 test_packaged_ui_mention._settings 同基线（language pin en，难度档 label
    # 与 chip title 依赖 locale 固定）。custom provider 不声明 thinking_mode，
    # 故 effortDisabled=False（档位可选）。default_model 独特便于定位。
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": "en",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x", "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "openai": {"enabled": False, "protocol": "openai-compatible", "api_key": "", "base_url": "", "org_id": "", "max_tokens": 1},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t", "api_key": "k", "base_url": "http://127.0.0.1:1", "model": MODEL, "default_model": MODEL, "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def _wait_session_effort(port: int, effort: str, timeout: float = 15.0) -> dict:
    """轮询到服务端会话落库的 thinking_effort == effort（完成信号，非固定等待）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = _sessions(port)
        if rows and rows[0].get("thinking_effort") == effort:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError(
        f"server should persist thinking_effort={effort!r}, got {rows[0].get('thinking_effort')!r}"
    )


def _sessions(port: int) -> list:
    import urllib.request

    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/sessions?project_slug=default", timeout=5
    ) as r:
        return json.loads(r.read().decode())


def test_packaged_ui_model_effort_single_click_sticks(tmp_path):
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

    env = dict(os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1", GINNO_RUNTIME_PORT=str(PORT))
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(PORT)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            from playwright.sync_api import expect

            page.goto(f"http://127.0.0.1:{PORT}/", wait_until="load")
            # 页面就绪的可观察信号：composer 已渲染可输入。
            composer = page.locator("textarea").first
            expect(composer).to_be_enabled()

            # 1) 造一个 session：首条消息（fake LLM 即回）。会话模型 = 默认
            #    provider(custom) 的 default_model = MODEL。
            ta = page.locator("textarea").first
            ta.fill("hello effort test")
            ta.press("Enter")
            # 服务端落库（轮询完成信号，非固定等待）
            deadline = time.time() + 15
            while time.time() < deadline and len(_sessions(PORT)) == 0:
                time.sleep(0.1)
            assert len(_sessions(PORT)) == 1, "first message should create one session"
            # 客户端拿到会话态：chip 切到 session 态 title 并显示会话模型
            chip = page.locator(f'button[title*="{CHIP_TITLE_FRAG}"]').first
            expect(chip).to_be_visible()
            expect(chip).to_contain_text(MODEL)

            # 2) 点开菜单；可观察信号 = 模型行的思考档位展开箭头已渲染。
            chip.click()
            arrow = page.locator(f'[role="button"][title="{ARROW_TITLE}"]').first
            expect(arrow).to_be_visible()
            assert arrow.get_attribute("aria-expanded") == "false"

            # 3) 点箭头内联展开思考档位手风琴；aria-expanded 翻 true 即就绪。
            arrow.click()
            expect(arrow).to_have_attribute("aria-expanded", "true")

            # 监听会话 PATCH 请求——这是区分新旧实现的**确定性判据**：
            # 修复后点一次难度档只发一条含 provider+model+thinking_effort 的原子
            # PATCH；旧实现发两条并发 PATCH（{provider,model} 与 {thinking_effort}），
            # 二者各自用完整 r.session 覆盖本地状态，模型 PATCH 晚到就把新档位冲回
            # （= 用户「点两次才到位」）。localhost 太快、角标回弹不一定复现，故以
            # PATCH 条数为准。
            patch_bodies: list = []

            def _on_request(req):
                if req.method == "PATCH" and "/api/sessions/" in req.url:
                    # playwright-python：post_data 是属性（Optional[str]），非方法。
                    body = getattr(req, "post_data", None)
                    try:
                        patch_bodies.append(json.loads(body) if body else {})
                    except Exception:
                        patch_bodies.append({})

            page.on("request", _on_request)

            # 4) 点一次 "High · deep" 难度档（= 选模型 + 设档 + 关闭，单条原子 PATCH）
            high = page.get_by_role("button", name=HIGH_LABEL, exact=True).first
            expect(high).to_be_visible()
            expect(high).to_have_attribute("aria-pressed", "false")
            high.click()

            # 5) 沉降信号：菜单关闭 + chip 角标变 HI（客户端已应用）+ 服务端
            #    持久化读到 thinking_effort=high；三者都是完成信号，非固定等待。
            expect(high).to_have_count(0)
            expect(chip).to_contain_text("HI")
            _wait_session_effort(PORT, "high")
            # 5a) 确定性判据：恰好一条 PATCH，三字段齐全（旧实现=两条 → 失败）。
            assert len(patch_bodies) == 1, (
                f"ONE effort click should issue exactly ONE atomic PATCH "
                f"(provider+model+thinking_effort); got {len(patch_bodies)}: {patch_bodies}"
            )
            assert patch_bodies[0].get("thinking_effort") == "high", (
                f"the single PATCH should carry thinking_effort=high, got {patch_bodies[0]!r}"
            )
            assert patch_bodies[0].get("model") == MODEL, (
                f"the single PATCH should carry model={MODEL}, got {patch_bodies[0]!r}"
            )
            # 5b) 角标不回弹（修复后确定性成立）。
            assert "HI" in chip.inner_text(), (
                f"after ONE click the chip badge should read HI and persist (no revert), "
                f"got {chip.inner_text()!r}"
            )

            # 6) 服务端持久化校验（_wait_session_effort 已等到落库）
            sess = _sessions(PORT)[0]
            assert sess.get("thinking_effort") == "high", (
                f"server should persist thinking_effort=high, got {sess.get('thinking_effort')!r}"
            )

            # 7) 重开菜单 → "High · deep" 档仍呈选中态（violet 高亮），证明状态
            #    未在客户端被冲掉。注意：手风琴 expanded 状态在菜单开合间保持
            #    （ModelChipMenu 组件不随 open 重挂载），故重开后档位可能已展开；
            #    仅在未见档位时才点箭头，避免把已展开的手风琴收起。
            chip.click()
            arrow2 = page.locator(f'[role="button"][title="{ARROW_TITLE}"]').first
            expect(arrow2).to_be_visible()
            # 手风琴展开态在菜单开合间保持（ModelChipMenu 不随 open 重挂载）：
            # 只在未展开时点箭头，避免把已展开的收起。
            if arrow2.get_attribute("aria-expanded") != "true":
                arrow2.click()
            expect(arrow2).to_have_attribute("aria-expanded", "true")
            high2 = page.get_by_role("button", name=HIGH_LABEL, exact=True).first
            expect(high2).to_be_visible()
            cls = high2.get_attribute("class") or ""
            assert re.search(r"violet", cls), (
                f"reopened menu should keep {HIGH_LABEL!r} highlighted as selected, class={cls!r}"
            )
            browser.close()
    finally:
        sc.stop_sidecar(proc)


def test_codex_model_effort_is_model_specific_and_persists(tmp_path, monkeypatch):
    import test_packaged_ui_tasks_overview as smoke
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    port = smoke._free_port()
    sol = "codex/gpt-6.2-sol"
    older = "codex/gpt-5.3-codex"
    settings = _settings()
    settings["providers"]["custom"].update(
        models=[MODEL, sol, older],
        model_tags={
            sol: {"tag": "codex", "max_effort": "ultra"},
            older: {"tag": "codex", "max_effort": "xhigh"},
        },
    )
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            composer = page.locator("textarea").first
            composer.fill("hello Codex effort menu")
            composer.press("Enter")
            chip = page.locator(f'button[title*="{CHIP_TITLE_FRAG}"]').first
            expect(chip).to_contain_text(MODEL)
            chip.click()

            def expand(name):
                row = page.locator(f'[data-model-provider-id="custom"] [data-chat-model-id="{name}"]')
                row.locator('[data-model-efforts-toggle]').click()

            maximum = page.locator('[data-thinking-effort="max"]')
            extra_high = page.locator('[data-thinking-effort="xhigh"]')
            ultra = page.locator('[data-thinking-effort="ultra"]')
            expand(older)
            expect(extra_high).to_be_visible()
            expect(maximum).to_have_count(0)
            expect(ultra).to_have_count(0)
            expand(sol)
            expect(maximum).to_be_visible()
            expect(extra_high).to_be_visible()
            expect(ultra).to_be_visible()
            expect(page.locator('[data-thinking-effort="off"]')).to_have_count(0)

            sid = _sessions(port)[0]["id"]
            path = f"/api/sessions/{sid}"
            patches = []

            def is_session_patch(request):
                return request.method == "PATCH" and request.url.endswith(path)

            page.on("request", lambda request: patches.append(request.post_data_json)
                    if is_session_patch(request) else None)
            with page.expect_response(lambda response: is_session_patch(response.request)) as result:
                extra_high.click()
            saved = result.value.json()
            assert saved["session"]["thinking_effort"] == "xhigh"
            expect(chip).to_contain_text("XHI")
            page.reload(wait_until="load")
            expect(chip).to_contain_text("XHI")
            assert patches == [{"provider": "custom", "model": sol, "thinking_effort": "xhigh"}]
            assert _sessions(port)[0]["thinking_effort"] == "xhigh"
            browser.close()
    finally:
        smoke._stop(proc, log)
