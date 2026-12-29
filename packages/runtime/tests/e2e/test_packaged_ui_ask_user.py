"""Playwright e2e: the ask_user card in a REAL browser against the PACKAGED sidecar.

Same harness as test_packaged_ui_playwright.py (real PyInstaller binary on a free
port, temp home, GINNO_FAKE_LLM, real Chromium), but walks the ambiguity flow
end to end: the agent parks the turn on an ask_user interrupt, the card renders
in the composer, the user clicks an option, the receipt folds into the bubble —
and the card SURVIVES A PAGE RELOAD, which is the property that separates it
from the permission prompt (a client-side ref that is lost on reload).

The second test is the one that pins the reload gap fixed during development:
`turn_state` must be probed unconditionally on socket open, otherwise a card
rebuilt from history after a reload renders disabled even though the backend is
still parked and would accept the answer.

Skips gracefully when the binary isn't built, playwright isn't installed, or the
port is taken.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

import _sidecar as sc
import pytest

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
# The sibling packaged-UI file owns 8899/8898; these are ours. Each test gets
# its OWN port: they share a harness, and a slow teardown of the first sidecar
# would otherwise leave the second skipping on "port already in use" — which is
# exactly the test that pins the reload fix, so it must never skip silently.
PORTS = {0: 8897, 1: 8896}

OPTION_A = "Ginno 全局 ~/.ginno/skills"
OPTION_B = "本仓库 .claude/skills"
HEADER = "选择安装位置"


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


def _launch_chromium(pw):
    try:
        return pw.chromium.launch()
    except Exception:
        import sys

        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"], check=False
        )
        return pw.chromium.launch()


def _wait_health(port: int, timeout: float = 60) -> None:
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
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "providers": {
            "anthropic": {
                "enabled": False, "protocol": "anthropic", "api_key": "",
                "default_model": "x", "base_url": "", "max_tokens": 1,
                "temperature": 0.7, "timeout_s": 5,
            },
            "openai": {
                "enabled": False, "protocol": "openai", "api_key": "",
                "default_model": "x", "base_url": "", "org_id": "", "max_tokens": 1,
            },
            "custom": {
                "enabled": True, "protocol": "openai-compatible", "name": "t",
                "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m",
                "max_tokens": 100, "temperature": 0.7, "timeout_s": 5,
            },
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def _ask_scripts(path: Path, mode: str = "single") -> None:
    """One scripted turn: park on ask_user, then finish once the answer lands."""
    group = [
        {"header": "口径", "question": "计入哪月？", "options": ["按下单月", "按退款月"]},
        {"header": "范围", "question": "导出哪些退款？", "options": ["跨月退款", "全部退款"],
         "allow_free_text": False},
        {"header": "文件名", "question": "导出的表叫什么？"},
    ]
    path.write_text(
        json.dumps(
            [
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "name": "ask_user",
                            "args": {"questions": group} if mode == "multi" else {
                                "question": "「导入 skill」装到哪个目录？",
                                "options": [OPTION_A, OPTION_B],
                                "header": HEADER,
                                "allow_free_text": mode != "fixed",
                            },
                        }
                    ],
                },
                {"content": "好，按你选的位置装好了。"},
            ]
        ),
        encoding="utf-8",
    )


@pytest.fixture
def app(tmp_path, request):
    """Boot the packaged sidecar + Chromium; yields (page, home).

    Parametrize indirectly to give each test a private port:
    ``@pytest.mark.parametrize("app", [8897], indirect=True)``.
    """
    port, mode = request.param if isinstance(request.param, tuple) else (request.param, "single")
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip(
            "playwright not installed (uv sync --group test && playwright install chromium)"
        )
    if _port_open(port):
        pytest.skip(f"port {port} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))
    scripts = tmp_path / "scripts.json"
    _ask_scripts(scripts, mode)

    env = dict(
        os.environ,
        GINNO_HOME=str(home),
        GINNO_FAKE_LLM="1",
        GINNO_FAKE_LLM_SCRIPTS=str(scripts),
        GINNO_RUNTIME_PORT=str(port),
    )
    if mode == "draft":
        env["GINNO_FAKE_LLM_DELAY"] = "2"
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = _launch_chromium(pw)
            page = browser.new_page(has_touch=mode == "multi")
            page.answer_action = mode
            page.answer_frames = []
            page.steer_frames = []

            def record(frame):
                if isinstance(frame, str) and frame.startswith("{"):
                    data = json.loads(frame)
                    if data.get("type") == "user_answer":
                        page.answer_frames.append(data)
                    elif data.get("type") == "steer":
                        page.steer_frames.append(data)

            page.on("websocket", lambda socket: socket.on("framesent", record))
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            page.wait_for_timeout(1500)
            yield page, home
            browser.close()
    finally:
        sc.stop_sidecar(proc)


def _send(page, text: str) -> None:
    """Type into the welcome composer and send (sessions are created lazily)."""
    ta = page.locator("textarea").first
    ta.click()
    ta.fill(text)
    ta.press("Enter")


def _card(page):
    """The question card, located by its header."""
    return page.locator(f"text={HEADER}").first


def _transcript_scroll(page) -> dict:
    """Where the transcript sits, found via the bubble's scrollable ancestor.

    Walking up from a known bubble is the only reliable way to pick the message
    list out of the several scrollable panels on the page.
    """
    return page.evaluate(
        """(needle) => {
          const node = Array.from(document.querySelectorAll('div'))
            .find(d => d.children.length === 0 && d.textContent.trim() === needle);
          if (!node) return {noBubble: true};
          let el = node.parentElement, sc = null;
          while (el) {
            const s = getComputedStyle(el);
            if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
                && el.scrollHeight > el.clientHeight + 10) { sc = el; break; }
            el = el.parentElement;
          }
          if (!sc) return {noScroller: true};
          return {scrollTop: Math.round(sc.scrollTop),
                  maxScroll: sc.scrollHeight - sc.clientHeight,
                  atBottom: sc.scrollHeight - sc.scrollTop - sc.clientHeight <= 2};
        }""",
        "导入 ponytail skill",
    )


@pytest.mark.parametrize("app", [PORTS[0]], indirect=True)
def test_card_renders_answer_folds_and_survives_reload(app):
    page, _home = app

    _send(page, "导入 ponytail skill")
    _card(page).wait_for(timeout=20_000)
    assert page.locator(f"text={OPTION_A}").count() >= 1
    assert page.locator(f"text={OPTION_B}").count() >= 1
    # the Skip escape hatch is always offered alongside the options
    assert page.locator("[data-question-composer]").get_by_role("button", name="Skip", exact=True).is_visible()

    page.locator(f"text={OPTION_B}").first.click()

    # the receipt folds into the transcript once the turn resumes
    page.locator(f"text=Chosen: {OPTION_B}").first.wait_for(timeout=20_000)
    page.locator("text=好，按你选的位置装好了。").first.wait_for(timeout=20_000)

    # THE property the permission prompt does not have: a reload rebuilds the
    # card from the checkpoint (question from the tool_call, answer from the
    # tool result) instead of losing it.
    page.reload(wait_until="load")
    page.wait_for_timeout(2000)
    assert page.locator(f"text=Chosen: {OPTION_B}").count() >= 1, (
        "the answered card must come back from history after a reload"
    )
    # …and it is a receipt, not a live question again
    assert page.locator(f"text={OPTION_A}").count() == 0

    # Scroll landing is deterministic: whenever the transcript overflows it must
    # sit at the BOTTOM. It used to depend on whether the pin frame beat the
    # transcript's progressive layout — the same session landed at scrollTop 0
    # in a tall viewport and mid-transcript in a short one, which is how a first
    # message ends up invisible with no scrollbar hint that anything is above.
    page.set_viewport_size({"width": 1100, "height": 560})
    page.wait_for_timeout(1200)
    scroll = _transcript_scroll(page)
    if not scroll.get("noScroller"):
        assert scroll["atBottom"], f"transcript must land at the bottom: {scroll}"


@pytest.mark.parametrize("app", [PORTS[1]], indirect=True)
def test_pending_card_survives_reload_and_is_still_answerable(app):
    """Regression for the reload gap: after a reload the client has no memory of
    the turn, so the (unconditional) turn_state probe is the only thing that
    keeps the rebuilt pending card interactive. Without it the card renders
    disabled while the backend is still parked and would accept the answer."""
    page, _home = app

    _send(page, "导入 ponytail skill")
    _card(page).wait_for(timeout=20_000)

    page.reload(wait_until="load")
    page.wait_for_timeout(2500)

    # still pending (blank receipt), options present
    _card(page).wait_for(timeout=20_000)
    assert page.locator("text=Chosen").count() == 0, "the question is unanswered"
    assert page.locator(f"text={OPTION_A}").count() >= 1

    # …and ANSWERABLE: clicking resumes the parked turn.
    page.locator(f"text={OPTION_A}").first.click()
    page.locator(f"text=Chosen: {OPTION_A}").first.wait_for(timeout=20_000)
    page.locator("text=好，按你选的位置装好了。").first.wait_for(timeout=20_000)

# --------------------------------------------------------------------------- #
# inline numbered choices (no `options` arg) → quick-reply buttons
# --------------------------------------------------------------------------- #
INLINE_Q = (
    "你要把 skill 装到哪个位置？请直接回复 1 / 2 / 3：\n\n"
    "1. 当前仓库 .claude/skills → ~/workspace/dev/demo/.claude/skills/\n"
    "2. Ginno 全局 → ~/.ginno/skills/\n"
    "3. 两个都装\n"
)


def _inline_scripts(path: Path) -> None:
    """A question with NO options — the choices are numbered in the body.

    This is the shape the model fell back to on 2026-09-20 after its array
    argument was rejected twice; the card must still offer clickable choices
    instead of making the user type a digit."""
    path.write_text(
        json.dumps(
            [
                {
                    "content": "",
                    "tool_calls": [
                        {"name": "ask_user", "args": {"question": INLINE_Q, "header": HEADER}}
                    ],
                },
                {"content": "好，装到全局了。"},
            ]
        ),
        encoding="utf-8",
    )


@pytest.fixture
def app_inline(tmp_path, request):
    """Same harness, an inline-choices script, its own port."""
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    port = request.param
    if _port_open(port):
        pytest.skip(f"port {port} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))
    scripts = tmp_path / "scripts.json"
    _inline_scripts(scripts)

    env = dict(
        os.environ,
        GINNO_HOME=str(home),
        GINNO_FAKE_LLM="1",
        GINNO_FAKE_LLM_SCRIPTS=str(scripts),
        GINNO_RUNTIME_PORT=str(port),
    )
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = _launch_chromium(pw)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            page.wait_for_timeout(1500)
            yield page, home
            browser.close()
    finally:
        sc.stop_sidecar(proc)


@pytest.mark.parametrize("app_inline", [8895], indirect=True)
def test_inline_numbered_choices_become_buttons(app_inline):
    page, _home = app_inline

    _send(page, "导入 skill")
    _card(page).wait_for(timeout=20_000)

    # Each numbered line is a BUTTON (getByRole excludes the body text, which
    # renders the same lines as markdown).
    b1 = page.get_by_role("button", name="当前仓库 .claude/skills")
    b2 = page.get_by_role("button", name="Ginno 全局")
    b3 = page.get_by_role("button", name="两个都装")
    b1.wait_for(timeout=10_000)
    assert b2.count() == 1 and b3.count() == 1

    # One click replies for the user — no typing.
    b2.click()
    page.locator("text=Chosen:").first.wait_for(timeout=20_000)
    page.locator("text=好，装到全局了。").first.wait_for(timeout=20_000)

    # …and the reply is the line text, so the model gets the full choice.
    page.locator("text=Ginno 全局 →").first.wait_for(timeout=10_000)


@pytest.mark.parametrize("app_inline", [8894], indirect=True)
def test_inline_choices_survive_reload(app_inline):
    page, _home = app_inline
    _send(page, "导入 skill")
    _card(page).wait_for(timeout=20_000)
    page.reload(wait_until="load")
    page.wait_for_timeout(2500)
    # still pending, still clickable after the reload
    b = page.get_by_role("button", name="两个都装")
    b.wait_for(timeout=20_000)
    b.click()
    page.locator("text=Chosen:").first.wait_for(timeout=20_000)

@pytest.mark.parametrize("app", [(8893, "keyboard"), (8892, "button")], indirect=True)
def test_answer_composer_single(app):
    from playwright.sync_api import expect

    page, _home = app
    _send(page, "用自定义答案")
    editor = page.locator('[data-question-composer="single"]')
    expect(editor).to_be_visible(timeout=20_000)
    expect(page.locator("textarea:visible")).to_have_count(1)
    field = editor.locator("textarea")
    submit = editor.get_by_test_id("question-next")
    expect(submit).to_be_disabled()
    field.fill("其他安装位置")
    field.press("Shift+Enter")
    expect(editor).to_be_visible()
    expect(submit).to_be_enabled()
    # A side question gets its own draft. Leaving it must preserve the answer.
    editor.get_by_test_id("composer-btw-toggle").click()
    field.fill("想确认一下")
    field.press("Escape")
    expect(field).to_have_value("其他安装位置\n")
    if page.answer_action == "keyboard":
        field.press("Enter")
    else:
        submit.click()
    expect(page.get_by_text("Chosen: 其他安装位置", exact=True)).to_be_visible(timeout=15_000)
    expect(page.get_by_text("好，按你选的位置装好了。")).to_be_visible(timeout=15_000)
    assert len(page.answer_frames) == 1
    assert page.answer_frames[0]["answer"] == "其他安装位置"
    assert page.answer_frames[0]["qid"] and page.answer_frames[0]["question_id"]


@pytest.mark.parametrize("app", [(8891, "multi")], indirect=True)
def test_group_reviews_before_sending_one_frame(app):
    from playwright.sync_api import expect

    page, _home = app
    _send(page, "核对跨月退款")
    editor = page.locator('[data-question-composer="multi"]')
    expect(editor).to_be_visible(timeout=20_000)
    page.set_viewport_size({"width": 390, "height": 480})
    field = editor.locator("textarea")
    assert field.evaluate("e => e.getBoundingClientRect().height >= 44")
    choice = editor.get_by_role("button", name="按下单月")
    expect(choice).to_be_visible()
    assert choice.evaluate("""e => {const r = e.getBoundingClientRect();
      return r.width >= 44 && r.height >= 44 && e.contains(document.elementFromPoint(
        r.x + r.width/2, r.y + r.height/2))}""")
    editor.get_by_role("button", name="文件名").click()
    field.fill("12 月明细")
    field.press("Enter")
    editor.get_by_role("button", name="按下单月").click()
    expect(field).to_have_count(0)
    editor.get_by_role("button", name="全部退款").click()
    submit = editor.get_by_role("button", name="Submit all (3)")
    expect(submit).to_be_visible()
    assert submit.evaluate("""e => { const r = e.getBoundingClientRect();
      return e.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2)) }""")
    editor.get_by_role("button", name="Skip all").click()
    editor.get_by_role("button", name="Cancel").click()
    editor.get_by_role("button", name="按下单月").click()
    field.fill("按实际到账月份")
    field.press("Enter")
    expect(editor.get_by_text("12 月明细", exact=True)).to_be_visible()
    assert not page.answer_frames
    submit.click()
    expect(page.get_by_text("好，按你选的位置装好了。")).to_be_visible(timeout=15_000)
    assert len(page.answer_frames) == 1
    sent = page.answer_frames[0]
    assert sent["multi"] and sent["qid"] and sent["question_id"]
    assert sent["answers"] == [
        {"answer": "按实际到账月份", "option_index": None, "skip": False},
        {"answer": "全部退款", "option_index": 1, "skip": False},
        {"answer": "12 月明细", "option_index": None, "skip": False},
    ]
    expect(editor).to_have_count(0)
    page.reload(wait_until="load")
    expect(page.get_by_text("按实际到账月份", exact=False).first).to_be_visible(timeout=15_000)
    expect(editor).to_have_count(0)

@pytest.mark.parametrize("app", [(8890, "draft")], indirect=True)
def test_answer_and_normal_draft_survive_switching_sessions(app):
    from playwright.sync_api import expect

    page, _home = app
    _send(page, "草稿保护检查")
    normal = page.locator("[data-chat-session] [data-chat-composer] textarea")
    expect(page.locator("[data-chat-session]")).to_have_count(1, timeout=10_000)
    normal.fill("核对后再导出，不要现在发送")
    editor = page.locator('[data-question-composer="single"]')
    expect(editor).to_be_visible(timeout=20_000)
    answer = editor.locator("textarea")
    expect(answer).to_have_value("")
    answer.fill("单独的回答草稿")
    editor.get_by_role("button", name="Original draft").click()
    expect(editor.get_by_text("核对后再导出，不要现在发送", exact=True)).to_be_visible()
    editor.get_by_role("button", name="Back to question").last.click()
    expect(answer).to_have_value("单独的回答草稿")
    page.get_by_text("New session", exact=True).first.click()
    expect(editor).to_have_count(0)
    page.locator("[data-workspace-pane=sessions] button").filter(has_text="草稿保护检查").first.click()
    expect(answer).to_have_value("单独的回答草稿", timeout=15_000)
    expect(editor.get_by_test_id("question-next")).to_be_enabled()
    answer.press("Enter")
    expect(page.get_by_text("好，按你选的位置装好了。")).to_be_visible(timeout=15_000)
    expect(normal).to_have_value("核对后再导出，不要现在发送")
    assert [item["answer"] for item in page.answer_frames] == ["单独的回答草稿"]


@pytest.mark.parametrize("app", [(8889, "multi")], indirect=True)
def test_skip_group_only_after_confirmation(app):
    from playwright.sync_api import expect

    page, _home = app
    _send(page, "跳过整组问题")
    editor = page.locator('[data-question-composer="multi"]')
    expect(editor).to_be_visible(timeout=20_000)
    editor.get_by_role("button", name="按退款月").click()
    editor.get_by_role("button", name="Skip all").click()
    assert not page.answer_frames
    editor.get_by_role("button", name="Confirm skip all").click()
    expect(page.get_by_text("好，按你选的位置装好了。")).to_be_visible(timeout=15_000)
    assert len(page.answer_frames) == 1
    assert page.answer_frames[0]["skip"] is True
    assert "answers" not in page.answer_frames[0]


@pytest.mark.parametrize("app", [(8888, "fixed")], indirect=True)
def test_fixed_question_redirect_is_not_free_text(app):
    from playwright.sync_api import expect

    page, _home = app
    _send(page, "固定选项测试")
    editor = page.locator('[data-question-composer="single"]')
    expect(editor).to_be_visible(timeout=20_000)
    editor.locator("textarea").fill("先给出预览")
    editor.get_by_role("button", name="Skip and redirect").click()
    expect(page.get_by_text("好，按你选的位置装好了。")).to_be_visible(timeout=15_000)
    assert len(page.answer_frames) == 1
    assert page.answer_frames[0]["skip"] and not page.answer_frames[0]["answer"]
    assert page.steer_frames and page.steer_frames[0]["message"] == "先给出预览"
