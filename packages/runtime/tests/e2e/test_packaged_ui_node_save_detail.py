"""Packaged-UI e2e：Studio NodeInspector 保存被拒时透传服务端 detail（Q6）。

现象：节点编辑（dry-run 预览 → Apply）保存失败时只显示泛型
「Save failed (the server rejected this DSL)」，服务端 400 body.detail
（DSL 校验的具体原因）被丢弃，用户无从知道改什么。

契约：
* PUT /api/workflows/{id} 400 + {"detail": "..."} → 行内错误显示
  「Save failed: <detail>」（detail 原文可见，selectable）；
* 409（version CAS 的并发冲突）同样透传——分型依据是
  jsonStrict 抛错的 ginnoStatus，而不是笼统吞掉；
* 断连（route.abort → TypeError）→ 仍显示中性的
  「Unable to connect to runtime」，不漏浏览器技术串。

复用 tasks_overview 的 source/strict harness（GINNO_E2E_RUNTIME=source 时
spawn 源码 sidecar + repo 内 apps/web/out；随机空闲端口 + 临时 GINNO_HOME，
不碰 8787 与真实设置）。创建工作流/dry-run 走真实服务端，只有被测的
PUT 用 page.route mock 故障态。
"""

from __future__ import annotations

import re

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.fixture
def app(tmp_path, request):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.set_viewport_size({"width": getattr(request, "param", 1440), "height": 900})
            try:
                yield page, port, f"http://127.0.0.1:{port}"
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def _two_llm_workflow(port: int, name: str = "q6 save detail") -> str:
    dsl = {
        "entry": "s1",
        "nodes": [
            {"id": "s1", "type": "llm", "prompt": "first"},
            {"id": "s2", "type": "llm", "prompt": "second"},
        ],
        "edges": [{"from": "s1", "to": "s2"}],
    }
    wf = smoke._api(port, "POST", "/api/workflows", {"name": name, "dsl": dsl})["workflow"]
    return wf["id"]


def test_node_save_rejection_shows_server_detail(app):
    from playwright.sync_api import expect

    page, port, base = app
    wid = _two_llm_workflow(port)
    page.goto(f"{base}/workflows#wf={wid}&node=s1&tab=design")

    # Inspector 挂载（节点 id 标题出现）。
    expect(page.get_by_text("s1", exact=True).first).to_be_visible(timeout=20_000)

    # 改 goal（第一个 textarea）→ dirty → "Save as new version" 可点。
    goal = page.locator('label:text-is("goal") + textarea')
    goal.fill("edited goal for q6")
    save = page.get_by_role("button", name="Save as new version")
    expect(save).to_be_enabled()
    # dry-run 走真实服务端（2 节点合法 DSL 必过）→ diff 确认卡出现。
    save.click()
    apply = page.get_by_role("button", name=re_apply())
    expect(apply).to_be_visible(timeout=15_000)

    # Mock 三种故障态：400（detail）→ 409（detail）→ 断连。
    state = {"mode": "400"}
    detail_400 = "node s2: 'prompt' must be a non-empty string"
    detail_409 = "version conflict: base 3 != 2"

    def intercept(route):
        if route.request.method != "PUT":
            route.continue_()
            return
        if state["mode"] == "abort":
            route.abort()
            return
        status = 400 if state["mode"] == "400" else 409
        body = detail_400 if status == 400 else detail_409
        route.fulfill(status=status, content_type="application/json", body=f'{{"detail": "{body}"}}')

    page.route(f"**/api/workflows/{wid}", intercept)

    # ① 400：行内错误必须含服务端 detail 原文，而不是泛型 saveRejected。
    apply.click()
    expect(page.get_by_text(f"Save failed: {detail_400}", exact=False)).to_be_visible(timeout=10_000)
    # 泛型文案不应再出现（透传成功即取代）。
    expect(page.get_by_text("the server rejected this DSL", exact=False)).to_have_count(0)

    # ② 409：diff 确认卡仍在（保存未成功不退出编辑态），再点 Apply。
    state["mode"] = "409"
    apply.click()
    expect(page.get_by_text(f"Save failed: {detail_409}", exact=False)).to_be_visible(timeout=10_000)

    # ③ 断连：中性 runtimeUnreachable，不漏 "Failed to fetch"。
    state["mode"] = "abort"
    apply.click()
    expect(page.get_by_text("Unable to connect to runtime", exact=False)).to_be_visible(timeout=10_000)
    expect(page.get_by_text("Failed to fetch", exact=False)).to_have_count(0)
    page.get_by_role("button", name="Versions", exact=True).click()
    page.get_by_role("button", name="Design", exact=True).click()
    page.locator('[data-node-id="s1"]').click()
    expect(goal).to_have_value("edited goal for q6")
    expect(page.get_by_text("Unsaved changes", exact=True)).to_be_visible()

    # 服务端终态：三次失败的 PUT 都被 mock 拦截，真实 DSL 未被改动。
    wf = smoke._api(port, "GET", f"/api/workflows/{wid}")["workflow"]
    goals = [n.get("goal") for n in wf["dsl"]["nodes"]]
    assert goals == [None, None], f"mock 拦截期间服务端不得收到写入: {goals}"


def re_apply() -> re.Pattern[str]:
    return re.compile(r"Apply.*v2")


def test_node_save_success_path_unmocked(app):
    """对照：无 mock 时真实 PUT 成功——onSaved 生效、编辑卡收起（不回归）。"""
    from playwright.sync_api import expect

    page, port, base = app
    wid = _two_llm_workflow(port)
    page.goto(f"{base}/workflows#wf={wid}&node=s1&tab=design")
    expect(page.get_by_text("s1", exact=True).first).to_be_visible(timeout=20_000)

    page.locator('label:text-is("goal") + textarea').fill("edited goal for q6 success")
    page.get_by_role("button", name="Save as new version").click()
    apply = page.get_by_role("button", name=re_apply())
    expect(apply).to_be_visible(timeout=15_000)
    apply.click()
    # diff 确认卡收起 = commit 成功（失败时卡片保留并显示错误）。
    expect(apply).to_have_count(0, timeout=10_000)
    expect(page.get_by_text("Unsaved changes", exact=True)).to_have_count(0)
    expect(page.locator('label:text-is("goal") + textarea')).to_have_value("edited goal for q6 success")

    wf = smoke._api(port, "GET", f"/api/workflows/{wid}")["workflow"]
    assert [n.get("goal") for n in wf["dsl"]["nodes"]] == ["edited goal for q6 success", None]


@pytest.mark.parametrize("app", [390, 1440], indirect=True)
def test_node_draft_navigation_and_version_conflict(app):
    from playwright.sync_api import expect

    page, port, base = app
    mobile = page.viewport_size["width"] == 390
    wid = _two_llm_workflow(port, "Draft workflow A")
    other = _two_llm_workflow(port, "Draft workflow B")
    path = f"/api/workflows/{wid}"
    page.goto(f"{base}/workflows#wf={wid}&node=s1&tab=design")

    inspector = page.get_by_role("complementary", name="Inspector")
    goal = inspector.locator('label:text-is("goal") + textarea')
    save = inspector.get_by_role("button", name="Save as new version")
    discard = inspector.get_by_role("button", name="Discard draft")
    unsaved = inspector.get_by_text("Unsaved changes", exact=True)
    note = inspector.get_by_role("textbox", name="Version note (optional)")
    apply = inspector.get_by_role("button", name=re_apply())

    def close_inspector():
        if mobile:
            inspector.get_by_role("button", name="Close", exact=True).click()

    def select_node(node_id):
        page.locator(f'[data-node-id="{node_id}"]').click()
        expect(inspector.get_by_text(f"Node · {node_id}", exact=True)).to_be_visible()

    def select_workflow(workflow_id, name):
        if mobile:
            page.get_by_role("combobox", name="Workflows").select_option(f"workflow:{workflow_id}")
        else:
            page.get_by_role("button", name=re.compile(rf"{name}\s+v1")).click()
        expect(page).to_have_url(re.compile(rf"#wf={workflow_id}(?:&|$)"))

    if mobile:
        page.get_by_role("button", name="Inspector", exact=True).click()
    expect(inspector.get_by_text("Node · s1", exact=True)).to_be_visible(timeout=20_000)
    goal.fill("draft A/s1")
    expect(unsaved).to_be_visible()
    save.click()
    note.fill("retained version note")

    close_inspector()
    select_node("s2")
    expect(goal).to_have_value("")
    goal.fill("draft A/s2")
    close_inspector()
    select_node("s1")
    expect(goal).to_have_value("draft A/s1")
    expect(apply).to_have_count(0)

    close_inspector()
    select_workflow(other, "Draft workflow B")
    select_node("s1")
    expect(goal).to_have_value("")
    goal.fill("draft B/s1")
    discard.click()
    expect(goal).to_have_value("")
    expect(unsaved).to_have_count(0)

    close_inspector()
    select_workflow(wid, "Draft workflow A")
    select_node("s1")
    expect(goal).to_have_value("draft A/s1")
    close_inspector()
    page.get_by_role("button", name="Versions", exact=True).click()
    page.get_by_role("button", name="Design", exact=True).click()
    select_node("s1")
    expect(goal).to_have_value("draft A/s1")
    save.click()
    expect(note).to_have_value("retained version note")

    # Write the external update after the browser has built its request, then
    # let that exact request reach the real PUT endpoint.
    sent = []

    def advance_before_apply(route):
        if route.request.method == "PUT":
            sent.append(route.request.post_data_json)
            wf = smoke._api(port, "GET", path)["workflow"]
            wf["dsl"]["nodes"][0]["goal"] = "external v2"
            assert smoke._api(port, "PUT", path, {"dsl": wf["dsl"]})["workflow"]["version"] == 2
        route.continue_()

    page.route(f"**{path}", advance_before_apply)
    with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == "PUT") as response:
        apply.click()
    assert response.value.status == 409
    assert [item["expected_version"] for item in sent] == [1]
    expect(inspector.get_by_text("This draft is based on v1.", exact=False)).to_be_visible()
    expect(goal).to_have_value("draft A/s1")
    expect(save).to_be_disabled()

    close_inspector()
    select_node("s2")
    expect(goal).to_have_value("draft A/s2")
    close_inspector()
    select_node("s1")
    discard.click()
    expect(goal).to_have_value("external v2")
    expect(unsaved).to_have_count(0)
    assert [v["version"] for v in smoke._api(port, "GET", f"{path}/versions")["versions"]] == [1, 2]
