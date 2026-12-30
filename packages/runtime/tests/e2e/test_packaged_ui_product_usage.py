"""Product usage on the static export with an isolated sidecar and synthetic aggregates."""

import json
from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e
PATH = "/settings/data/product-usage"


def _report(days):
    end = date(2025, 1, 2)
    daily = [
        dict(date=(end - timedelta(days=i)).isoformat(), sessions=0, turns=0, requests=0)
        for i in reversed(range(days))
    ]
    totals = dict(active_days=0, sessions=0, turns=0, requests=0)
    sources = []
    if days != 7:
        daily[-2].update(sessions=1, turns=4, requests=5)
        daily[-1].update(sessions=2, turns=2, requests=10)
        totals.update(active_days=2, sessions=2, turns=6, requests=15)
        sources = [
            dict(source=source, active_days=active, requests=count)
            for source, active, count in [
                ("chat", 2, 15), ("task", 1, 31), ("subagent", 3, 10),
                ("image_generation", 1, 3), ("btw", 1, 2), ("channel_resume", 1, 1),
            ]
        ]
    return dict(days=days, from_date=daily[0]["date"], to_date=end.isoformat(),
                totals=totals, daily=daily, sources=sources)


@pytest.fixture
def product(tmp_path, request, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    language = getattr(request, "param", "en")
    settings = smoke._settings()
    monkeypatch.setattr(smoke, "_settings", lambda: {**settings, "language": language})
    sidecar = smoke._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(has_touch=language == "zh-CN", timezone_id="America/Los_Angeles")
                page.add_init_script(f"localStorage.setItem('ginno.language', '{language}')")
                page.route("**/api/usage/product?*", lambda route: route.fulfill(
                    json=_report(int(parse_qs(urlsplit(route.request.url).query)["days"][0]))))
                yield page, f"http://127.0.0.1:{sidecar.port}"
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_product_usage(product):
    from playwright.sync_api import expect

    page, base = product
    page.set_viewport_size({"width": 1280, "height": 820})
    page.goto(base + PATH)
    panel = page.locator("[data-product-usage]")
    expect(panel.get_by_role("heading", name="Product usage")).to_be_visible()
    expect(panel).to_contain_text("2024-12-04 – 2025-01-02")
    expect(panel.locator("dl")).to_contain_text("Turns per active day · 3.0")
    expect(panel.locator("dl")).to_contain_text("Requests per turn · 2.5")
    info = panel.locator('[aria-live="polite"]')
    expect(info).to_contain_text("2025-01-01 · Peak")
    bars = panel.get_by_role("group", name="Chat trend").get_by_role("button")
    expect(bars).to_have_count(30)
    expect(panel.locator('button[aria-pressed][tabindex="0"]')).to_have_count(1)
    panel.get_by_label("Trend metric").press("Tab")
    expect(bars.nth(28)).to_be_focused()
    page.keyboard.press("Home")
    expect(bars.first).to_be_focused()
    page.keyboard.press("End")
    expect(bars.last).to_be_focused()
    page.keyboard.press("Tab")
    expect(panel.get_by_label("Sort features")).to_be_focused()
    bars.last.hover()
    expect(info).to_contain_text("Chat model requests 10")
    bars.last.press("ArrowLeft")
    expect(info).to_contain_text("2025-01-01 · Peak")
    for metric in ["sessions", "requests"]:
        panel.get_by_label("Trend metric").select_option(metric)
        expect(info).to_contain_text("2025-01-02 · Peak")
    rows = panel.locator("tbody tr")
    expect(rows).to_have_count(5)
    expect(rows.first).to_contain_text("Subagents")
    panel.get_by_label("Sort features").select_option("requests")
    expect(rows.first).to_contain_text("Background tasks")
    panel.get_by_text("Show all 6 sources", exact=False).click()
    expect(rows).to_have_count(6)
    expect(rows.last).to_contain_text("Channel resume")
    panel.get_by_text("Show fewer").click()
    expect(rows).to_have_count(5)
    panel.locator("summary").click()
    expect(panel.get_by_text("Only local usage logs", exact=False)).to_be_visible()
    page.set_viewport_size({"width": 900, "height": 600})
    page.get_by_role("button", name="Usage", exact=True).click()
    expect(page).to_have_url(base + "/settings/data/usage")
    expect(page.get_by_role("tab", name="Overview")).to_be_visible()
    page.get_by_role("button", name="Product usage", exact=True).click()
    expect(page).to_have_url(base + PATH)
    expect(info).to_contain_text("2025-01-01 · Peak")
    page.go_back()
    expect(page.get_by_role("tab", name="Overview")).to_be_visible()


def test_product_retry_and_late_response(product):
    from playwright.sync_api import expect

    page, base = product
    pending = []
    page.route("**/api/usage/product?days=14", lambda route: pending.append(route))
    page.route("**/api/usage/product?days=30", lambda route: route.fulfill(status=503, json={}), times=1)
    page.goto(base + PATH)
    panel = page.locator("[data-product-usage]")
    expect(panel.get_by_role("alert")).to_be_visible()
    panel.get_by_text("Retry", exact=True).click()
    expect(panel.locator("dl")).to_be_visible()
    with page.expect_request("**/api/usage/product?days=14"):
        panel.get_by_text("Last 14 days").click()
    expect(panel.get_by_role("status")).to_be_visible()
    panel.get_by_text("Last 7 days").click()
    expect(panel).to_contain_text("No chat requests")
    with page.expect_response("**/api/usage/product?days=14"):
        pending.pop().fulfill(json=_report(14))
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    expect(panel).to_contain_text("No feature requests")
    assert "NaN" not in panel.inner_text() and "Infinity" not in panel.inner_text()


@pytest.mark.parametrize("product", ["zh-CN"], indirect=True)
def test_product_touch_and_large_type(product):
    from playwright.sync_api import expect

    page, base = product
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base + PATH)
    panel = page.locator("[data-product-usage]")
    panel.get_by_text("近 14 天").tap()
    expect(panel).to_contain_text("2024-12-20 至 2025-01-02")
    for theme in ["light", "", "light pixel-desktop"]:
        page.evaluate("""theme => {
          document.documentElement.className = theme;
          document.documentElement.style.fontSize = '18px';
        }""", theme)
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert panel.locator("button, select, summary").evaluate_all(
            "els => els.every(el => el.offsetHeight >= 44 && el.offsetWidth >= 44)")
    panel.get_by_role("button", name="2025-01-02 聊天回合 2").tap()
    expect(panel.locator('[aria-live="polite"]')).to_contain_text("聊天模型请求 10")
    expect(panel.locator("tbody")).to_contain_text("图片生成")


def test_product_from_local_ledger(product, tmp_path):
    """Exercise the production reader, endpoint and view without a mocked response."""
    from playwright.sync_api import expect

    page, base = product
    page.unroute("**/api/usage/product?*")
    ledger = tmp_path / "usage"
    ledger.mkdir(exist_ok=True)
    today = date.today()

    def seed(ago, entries):
        day = today - timedelta(days=ago)
        with (ledger / f"requests-{day}.jsonl").open("w", encoding="utf-8") as out:
            for source, sid, tid in entries:
                out.write(json.dumps({
                    "source": source, "session_id": sid, "turn_id": tid,
                    "model": "private-model", "message": "private-input",
                    "ts": datetime.combine(day, time.min).timestamp(),
                }) + "\n")

    seed(20, [("chat", "private-session-2", "t-old")])
    seed(9, [("chat", "private-session", "t1"), ("task", "task-session", "a")])
    seed(1, [("chat", "private-session", "t1--a1-abcdef"), ("chat", "private-session", "t2"),
             ("title", "private-session", "hidden"), ("context_baseline", "private-session", "hidden"),
             ("task", "task-session", "b"), ("custom-private-name", "other-session", "c")])
    with page.expect_response("**/api/usage/product?days=30") as request:
        page.goto(base + PATH)
    assert request.value.ok
    payload = request.value.json()
    assert payload["totals"] == dict(active_days=3, sessions=2, turns=3, requests=4)
    assert payload["sources"] == [dict(source="chat", active_days=3, requests=4),
                                  dict(source="task", active_days=2, requests=2)]
    assert "private" not in request.value.text()
    panel = page.locator("[data-product-usage]")
    values = panel.locator("dt + dd")
    expect(values).to_have_text(["3 / 30 days", "2", "3", "4"])
    expect(panel.locator("tbody tr")).to_have_count(2)
    panel.get_by_text("Last 14 days", exact=True).click()
    expect(values).to_have_text(["2 / 14 days", "1", "2", "3"])
    panel.get_by_text("Last 7 days", exact=True).click()
    expect(values).to_have_text(["1 / 7 days", "1", "2", "2"])
    expect(panel.locator('[aria-live="polite"]')).to_contain_text((today - timedelta(days=1)).isoformat())
