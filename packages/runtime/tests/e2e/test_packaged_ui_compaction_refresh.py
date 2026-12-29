"""Packaged-UI e2e: 压缩完成后圆环预警与压缩建议卡立刻消失（不再等下一轮）。

回归：会话被压缩后，前端的上下文占用圆环与 context.pressure 建议卡都不刷新
（前者只认 usage 帧/切会话，后者只在切会话或 running true→false 时重拉）——
压缩完还挂着「接近压缩阈值」。现在压缩结束（compacting true→false）时重取
GET /api/sessions/{sid}/usage 并让 suggestions 重拉；后端判定也改用
last_chat_input_tokens（不再把压缩摘要请求的 input 当当前上下文）。
"""

from __future__ import annotations

import json
import re
import time

import pytest
import test_packaged_ui_tasks_overview as smoke
from test_packaged_ui_compaction import held_summary  # noqa: F401
from test_packaged_ui_transcript_event_rows import capture_socket, reconnect_session_socket, wait_for_session_socket

pytestmark = pytest.mark.e2e

SEED_TOKENS = 140_000  # window 200k → 阈值 150k；0.85×150k=127.5k ≤ 140k（预警但未到自动压缩点）


def _seed_usage(home, sid: str) -> None:
    day = time.strftime("%Y-%m-%d", time.localtime())
    usage_dir = home / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "session_id": sid,
        "project_slug": "default",
        "agent_id": None,
        "turn_id": None,
        "source": "chat",
        "provider": "custom",
        "model": "m",
        "input_tokens": SEED_TOKENS,
        "output_tokens": 10,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 0,
        "latency_ms": 100,
        "ok": True,
        "error": None,
    }
    with open(usage_dir / f"requests-{day}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("reconnects", [0, 3])
def test_compaction_finish_clears_pressure_card_and_ring_hint(tmp_path, monkeypatch, held_summary, reconnects):  # noqa: F811
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    model_url, release, summary_requests = held_summary
    settings = smoke._settings()
    settings["context"] = {"compact_keep_turns": 1, "compaction_enabled": False}
    settings["providers"]["custom"].update(
        base_url=model_url, default_model="m", timeout_s=65, context_window=200_000,
    )
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port, fake_llm=False)
    try:
        smoke._wait_health(port)
        title = "Pressure under compaction"
        created = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title,
            "provider": "custom", "model": "m",
        })
        sid = created["id"]
        _seed_usage(tmp_path, sid)

        # API 层前置：判定源成立（压缩前 context.pressure 必须存在）
        before = smoke._api(port, "GET", f"/api/sessions/{sid}/suggestions")
        assert "context.pressure" in [s["id"] for s in before.get("suggestions", [])], before

        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                capture_socket(page)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                row = page.locator(".nav-item").filter(has=page.get_by_text(title, exact=True))
                row.get_by_text(title, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)

                # 压缩前：建议卡 + 圆环悬浮预警都在
                expect(page.get_by_role("button", name="Compact now")).to_be_visible()
                expect(page.locator('span[title*="approaching the compaction threshold"]')).to_have_count(1)

                composer = page.locator("textarea").first
                for request, reply in [("First question", "The first answer."), ("Second question", "The second answer.")]:
                    composer.fill(request)
                    composer.press("Enter")
                    expect(page.get_by_text(reply, exact=True)).to_be_visible(timeout=15_000)
                    expect(page.get_by_title(re.compile(r"^Stop"))).to_have_count(0)

                composer.fill("/compact")
                composer.press("Escape")  # dismiss slash-command suggestions
                composer.press("Enter")
                deadline = time.time() + 15
                while not summary_requests and time.time() < deadline:
                    page.wait_for_timeout(100)
                assert summary_requests, "compaction summarizer request never reached the gateway"
                for _ in range(reconnects):
                    reconnect_session_socket(page, sid)
                    expect(page.get_by_text("The second answer.", exact=True)).to_have_count(1)
                release.set()

                # 压缩完成：圆环与建议卡立刻回到压后水位（不等下一轮模型调用）
                expect(page.locator('span[title*="approaching the compaction threshold"]')).to_have_count(0, timeout=15_000)
                expect(page.get_by_role("button", name="Compact now")).to_have_count(0, timeout=15_000)
                if reconnects:
                    reconnect_session_socket(page, sid)
                    expect(page.get_by_text("The second answer.", exact=True)).to_have_count(1)
                    expect(page.get_by_text("Second question", exact=True)).to_have_count(1)
                assert len(summary_requests) == 1
            finally:
                release.set()
                browser.close()
    finally:
        smoke._stop(proc, log)
