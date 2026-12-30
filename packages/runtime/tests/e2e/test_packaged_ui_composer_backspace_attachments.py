"""Packaged-UI e2e: 空输入 Backspace 删除附件（2026-12-30 用户反馈）。

场景：composer 只贴了图片（输入框为空），按 Backspace 应逐张删掉——
截图里两张图按两下就都消失；有文字时 Backspace 仍只退格文本，不误删
附件；文件芯片（更靠近光标）先于图片被删；修饰键组合不抢。

复用 test_packaged_ui_tasks_overview 的 source/packaged harness（随机端口
+ 临时 GINNO_HOME，不碰 8787 与真实设置）。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def app(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    scripts = tmp_path / "scripts.json"
    scripts.write_text(json.dumps([{"content": "e2e-backspace-session-ready"}]), encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts))
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                yield page, port
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def _enter_session(page, port: int) -> None:
    page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=20_000)
    ta.click()
    ta.fill("hi")
    ta.press("Enter")
    page.locator("text=e2e-backspace-session-ready").first.wait_for(timeout=30_000)


def _png(tmp_path: Path, name: str) -> Path:
    p = tmp_path / name
    p.write_bytes(PNG_1X1)
    return p


def _composer(page):
    return page.locator("[data-chat-composer]").first


def _img(page, name: str):
    return _composer(page).locator(f'img[alt="{name}"]')


def _wait_gone(page, name: str) -> None:
    _img(page, name).wait_for(state="detached", timeout=5_000)


def _attach(page, *paths: Path) -> None:
    page.locator('input[type="file"]').first.set_input_files([str(p) for p in paths])


def _selected(page):
    return _composer(page).locator('[data-attachment-selected="true"]')


def test_first_backspace_selects_then_second_deletes(app, tmp_path):
    """两段式：第一下只选中最后一张（色块垫在背后），第二下才删；两张图删两轮。"""
    page, port = app
    _enter_session(page, port)
    a, b = _png(tmp_path, "screen-a.png"), _png(tmp_path, "screen-b.png")
    _attach(page, a, b)
    _img(page, "screen-a.png").wait_for(state="visible", timeout=10_000)
    _img(page, "screen-b.png").wait_for(state="visible", timeout=10_000)

    ta = _composer(page).locator("textarea").first
    ta.click()
    ta.press("Backspace")
    # 第一下：一张都不删，最后一张（b）被选中且有色块垫底
    assert _img(page, "screen-a.png").count() == 1
    assert _img(page, "screen-b.png").count() == 1
    assert _selected(page).count() == 1
    b_wrap = _composer(page).locator('div[data-attachment-selected="true"]')
    assert b_wrap.locator('img[alt="screen-b.png"]').count() == 1
    b_wrap.locator('[data-testid="attachment-selected-block"]').wait_for(
        state="attached", timeout=3_000
    )
    assert b_wrap.locator('[data-testid="attachment-selected-block"]').evaluate(
        "el => el.getBoundingClientRect().width > 0 && getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'"
    )

    # 第二下：删掉被选中的 b，选中态清空、a 保留
    ta.press("Backspace")
    _wait_gone(page, "screen-b.png")
    assert _img(page, "screen-a.png").count() == 1
    assert _selected(page).count() == 0

    # 下一张重复同样两段：先选中再删
    ta.press("Backspace")
    assert _selected(page).count() == 1
    assert _composer(page).locator('div[data-attachment-selected="true"] img[alt="screen-a.png"]').count() == 1
    ta.press("Backspace")
    _wait_gone(page, "screen-a.png")
    assert page.locator('img[alt^="screen-"]').count() == 0


def test_first_backspace_selects_file_chip_before_image(app, tmp_path):
    """文件行更近光标：先选中文件芯片（底块变色），第二下删文件，再轮到图片。"""
    page, port = app
    _enter_session(page, port)
    img = _png(tmp_path, "mixed-img.png")
    doc = tmp_path / "note.json"
    doc.write_text('{"k": 1}', encoding="utf-8")
    _attach(page, img, doc)
    _img(page, "mixed-img.png").wait_for(state="visible", timeout=10_000)
    chip = _composer(page).get_by_text("note.json")
    chip.wait_for(state="visible", timeout=10_000)

    ta = _composer(page).locator("textarea").first
    ta.click()
    ta.press("Backspace")
    # 第一下：文件芯片被选中（色块底），都还在
    assert _selected(page).count() == 1
    assert _composer(page).locator('[data-attachment-selected="true"]').get_by_text("note.json").count() == 1
    assert _img(page, "mixed-img.png").count() == 1

    # 第二下：删文件，图片保留且未被选中
    ta.press("Backspace")
    chip.wait_for(state="detached", timeout=5_000)
    assert _img(page, "mixed-img.png").count() == 1
    assert _selected(page).count() == 0

    # 接下来图片也走两段式
    ta.press("Backspace")
    assert _composer(page).locator('div[data-attachment-selected="true"] img[alt="mixed-img.png"]').count() == 1
    ta.press("Backspace")
    _wait_gone(page, "mixed-img.png")


def test_backspace_with_text_edits_text_and_clears_selection(app, tmp_path):
    """选中后一打字选中态即清；有文字时 Backspace 只退格文本，不删附件。"""
    page, port = app
    _enter_session(page, port)
    img = _png(tmp_path, "guard.png")
    _attach(page, img)
    _img(page, "guard.png").wait_for(state="visible", timeout=10_000)

    ta = _composer(page).locator("textarea").first
    ta.click()
    ta.press("Backspace")  # 先选中
    assert _selected(page).count() == 1

    ta.type("abc")  # 输入变化 → 选中态清除
    assert _selected(page).count() == 0
    ta.press("Backspace")
    assert ta.input_value() == "ab", "有文字时 Backspace 应只退格文本"
    assert _img(page, "guard.png").count() == 1, "文本退格不得误删附件"

    ta.fill("")
    ta.press("Backspace")
    assert _selected(page).count() == 1
    ta.press("Backspace")
    _wait_gone(page, "guard.png")


def test_modified_backspace_neither_selects_nor_deletes(app, tmp_path):
    """Cmd/Ctrl/Alt/Shift + Backspace 不进入两段式（不选中也不删）。"""
    page, port = app
    _enter_session(page, port)
    img = _png(tmp_path, "mod.png")
    _attach(page, img)
    _img(page, "mod.png").wait_for(state="visible", timeout=10_000)

    ta = _composer(page).locator("textarea").first
    ta.click()
    ta.press("Alt+Backspace")
    page.wait_for_timeout(250)
    assert _selected(page).count() == 0
    assert _img(page, "mod.png").count() == 1
