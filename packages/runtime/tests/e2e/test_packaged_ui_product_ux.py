"""Five UX contracts on same-origin static export + isolated source/packaged runtime.

复用 ``test_packaged_ui_tasks_overview`` 的 source/strict harness
（GINNO_E2E_RUNTIME=source 时 spawn ``uv run ginno-runtime`` + repo 内
apps/web/out 静态导出；GINNO_E2E_STRICT=1 时环境缺失即 fail），随机空闲端口
+ 临时 GINNO_HOME，绝不碰 8787 与真实设置。成功流走真实服务端（断言打在
服务端终态），故障流用 page.route mock。

覆盖五项（2026-11-21 UX 批次；① 于 settings-integrity 批次改为 env 每键
CAS 契约）：
① 环境变量设置：首拉失败（断连/HTTP 503）→ 行锁定不 PATCH；重试成功后
   脏编辑可保存，PATCH /api/settings/env 的 body 是每键 CAS 载荷
   （key+version+value），服务端终态仅 env 变化、其它设置原样；
② 工作流删除：自建走确认弹窗（标题带名称 + 正文说明）、内置行无删除
   按钮、删除被拒时行内反馈且服务端定义仍在；dry-run 校验节点顺序
   （顺序反转 → 服务端可达性检查抓到悬空节点）；
③ 步骤编辑器：不写 JSON 建 2 步工作流 → 服务端 DSL 节点顺序/entry/edges
   正确；坏 JSON（nodes 含 null）提示定位到步骤编号、Create 禁用、
   json→steps 切换被拒且不丢名称/描述草稿；
④ 任务总览三档分组：只有排期任务时右栏徽标显示「Scheduled 1」而非
   运行中/进行中、tooltip 带三档 breakdown；parked ask_user 等待项分到
   「等你处理」组；
⑤ 键盘可达性：任务标题是真 button（可 Tab 聚焦、DOM 序在停止之前、
   Enter 打开任务页）；确认弹窗默认焦点在取消、Tab 循环不出弹窗、
   Esc 关闭后焦点回触发器。
"""

import json
import re

import pytest
import test_packaged_ui_ask_user as ask
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.fixture
def app(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    scripts = tmp_path / 'scripts.json'
    ask._ask_scripts(scripts)
    monkeypatch.setenv('GINNO_FAKE_LLM_SCRIPTS', str(scripts))
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                yield page, port, f'http://127.0.0.1:{port}'
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


@pytest.mark.parametrize("width", [200, 288, 360])
def test_sidebar_task_title_and_completed_summary(app, width):
    from uuid import uuid4

    from playwright.sync_api import expect

    from test_packaged_ui_transcript_event_rows import capture_socket, send_frame, wait_for_session_socket

    from ginno_runtime.session_meta import _session_meta_upsert

    page, port, base = app
    capture_socket(page)
    page.add_init_script(f"localStorage.setItem('ginno-sidebar-width', '{width}')")
    ids = {}
    for title, statuses in [("Design audit", ["running", "failed", "done"]), ("Installation", ["done", "done"])]:
        parent = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": "", "agent_id": "dev", "title": title,
        })
        smoke._api(port, "PATCH", f"/api/sessions/{parent['id']}", {"pinned": True})
        for i, status in enumerate(statuses):
            name = f"{title} {i} check mobile layout and keyboard navigation"
            ids[title, i] = parent["id"], uuid4().hex
            _session_meta_upsert("default", {
                **parent, "id": ids[title, i][1], "type": "subagent", "title": name,
                "parent_session_id": parent["id"], "depth": 1, "model": "provider/long-model-name-2026",
                "subagent": {"status": status, "goal": name, "origin": "agent", "agent_type": "implementer"},
            })
    page.goto(base)
    task = page.get_by_text("Design audit 0 check mobile layout and keyboard navigation", exact=True)
    expect(task).to_be_visible()
    expect(page.locator("#workspace-sessions")).to_have_css("width", f"{width}px")
    row = page.locator(".nav-item").filter(has=task)
    # Geometry is relative to the row so a wide viewport cannot hide a collapsed title.
    assert task.bounding_box()["width"] > row.bounding_box()["width"] * 0.5
    model = row.get_by_title("Actual model: provider/long-model-name-2026")
    expect(model).to_be_visible()
    assert model.bounding_box()["y"] > task.bounding_box()["y"]
    assert row.evaluate("r => r.scrollWidth <= r.clientWidth")
    expect(page.get_by_text("Design audit 1 check mobile layout and keyboard navigation", exact=True)).to_be_visible()
    completed = page.get_by_text("Installation 1 check mobile layout and keyboard navigation", exact=True)
    parent = page.locator(".nav-item").filter(has=page.get_by_text("Installation", exact=True))
    toggle = parent.get_by_role("button", name="Expand subtasks")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(toggle).to_contain_text("2")
    expect(completed).to_have_count(0)
    toggle.press("Enter")
    expect(completed).to_be_visible()
    page.reload()
    expect(completed).to_be_visible()
    parent.get_by_role("button", name="Collapse subtasks").click()
    expect(completed).to_have_count(0)
    expect(task).to_be_visible()
    expect(row.get_by_role("button", name="Stop subtask")).to_have_count(1)
    expect(parent.get_by_role("button", name="Expand subtasks")).to_have_accessible_name(
        "Expand subtasks · Completed · 2"
    )
    row.get_by_role("button", name="Stop subtask").focus()
    page.keyboard.press("Shift+Tab")
    expect(row.get_by_role("button").first).to_be_focused()
    assert task.evaluate("e => e.scrollWidth <= e.clientWidth")
    if width == 288:
        owner, child = ids["Design audit", 0]
        page.locator("#workspace-sessions").get_by_text("Design audit", exact=True).click()
        wait_for_session_socket(page, owner, require_turn_state=True)
        send_frame(page, owner, "subagent.status", session_id=child, parent_session_id=owner, status="summarizing")
        expect(row.get_by_title("Status: Compressing report")).to_be_visible()
        expect(row.get_by_role("button", name="Clear finished subtask")).to_have_count(0)
        send_frame(page, owner, "subagent.status", session_id=child, parent_session_id=owner, status="done")
        group = page.get_by_role("button", name="Completed · 2", exact=True)
        expect(group).to_have_attribute("aria-expanded", "false")
        expect(group.get_by_title("New unread replies — open to read")).to_be_visible()
        group.click()
        expect(row.get_by_title("Status: Completed")).to_be_visible()


def test_subagent_status_recovers_without_a_finish_event(app):
    from collections import Counter
    from uuid import uuid4

    from playwright.sync_api import expect

    from ginno_runtime.session_meta import _session_meta_patch, _session_meta_upsert

    page, port, base = app
    parent = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": "", "title": "Parent task",
    })
    cases = [
        ("Running child", "running", "done", "Running", "Completed"),
        ("Waiting child", "waiting", "failed", "Waiting for subtasks", "Failed"),
        ("Finished child", "done", "done", "Completed", "Completed"),
    ]
    children = {}
    for title, initial, *_ in cases:
        child = {
            **parent,
            "id": uuid4().hex,
            "type": "subagent",
            "title": title,
            "parent_session_id": parent["id"],
            "depth": 1,
            "subagent": {"status": initial, "goal": title, "origin": "agent", "result_summary": ""},
        }
        _session_meta_upsert("default", child)
        children[title] = child

    urls = {base + f"/api/sessions/{child['id']}": title for title, child in children.items()}
    reads = Counter()
    navigations = []

    def record_read(request):
        if request.method == "GET" and request.url in urls:
            reads[urls[request.url]] += 1
        if request.url.split("?")[0] == base + "/api/sessions":
            reads[request.method] += 1

    page.on("request", record_read)
    page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)
    page.clock.install()
    page.goto(base)
    page.get_by_role("button", name="Completed · 1", exact=True).click()
    for title, _, _, initial_label, _ in cases:
        row = page.locator(".nav-item").filter(has=page.get_by_text(title, exact=True))
        expect(row.get_by_title(f"Status: {initial_label}", exact=True)).to_be_visible()
    waiting = page.locator(".nav-item").filter(has=page.get_by_text("Waiting child", exact=True))
    expect(waiting.get_by_role("button").first).to_have_accessible_name(re.compile("Waiting for subtasks"))
    assert not any(reads[name] for name in children)
    initial_reads = reads.copy()
    initial_navigations = list(navigations)

    # Commit server-side results without broadcasting subagent.status.
    for title, initial, terminal, *_ in cases:
        if initial == terminal:
            continue
        child = children[title]
        sid = child["id"]
        assert _session_meta_patch("default", sid, {
            "subagent": {**child["subagent"], "status": terminal, "result_summary": title},
        })
        assert smoke._api(port, "GET", f"/api/sessions/{sid}")["subagent"]["status"] == terminal

    page.clock.fast_forward(10_000)
    expect(page.get_by_role("button", name="Failed · 1", exact=True)).to_be_visible()
    for title, _, _, _, terminal_label in cases:
        row = page.locator(".nav-item").filter(has=page.get_by_text(title, exact=True))
        expect(row.get_by_title(f"Status: {terminal_label}", exact=True)).to_be_visible()
    # A single changed index refreshes both children without polling each ID.
    assert reads["HEAD"] > initial_reads["HEAD"]
    assert reads["GET"] == initial_reads["GET"] + 1
    assert not any(reads[name] for name in children)
    assert navigations == initial_navigations

    with page.expect_response(lambda r: r.request.method == "HEAD" and r.url.split("?")[0] == base + "/api/sessions"):
        page.clock.fast_forward(20_000)
    assert reads["GET"] == initial_reads["GET"] + 1
    assert not any(reads[name] for name in children)


def test_manual_archive_moves_a_recent_session_out_of_today(app):
    from datetime import datetime, timezone

    from playwright.sync_api import expect

    page, port, base = app
    body = {"project_slug": "default", "workspace": "", "agent_id": "dev"}
    title = "[multica] Recent archive fixture"
    pinned_title = "Pinned archive fixture"
    recent = smoke._api(port, "POST", "/api/sessions", {**body, "title": title})
    sid = recent["id"]
    pinned = smoke._api(port, "POST", "/api/sessions", {**body, "title": pinned_title})["id"]
    assert smoke._api(port, "PATCH", f"/api/sessions/{pinned}", {"pinned": True})["ok"]

    page.clock.set_fixed_time(datetime.fromtimestamp(recent["created"], timezone.utc))
    page.goto(base)
    # 首装默认智能体视图（agent 方案 P01-05）；本例验证的是归档，切到时间视图。
    page.get_by_role("button", name="Time", exact=True).click()
    recent_row = page.locator(".nav-item").get_by_text(title, exact=True)
    pinned_row = page.locator(".nav-item").get_by_text(pinned_title, exact=True)
    expect(recent_row).to_be_visible()
    expect(page.get_by_text("Today", exact=True)).to_be_visible()
    expect(pinned_row).to_be_visible()

    archived = smoke._api(port, "POST", "/api/sessions/bulk", {"action": "archive", "ids": [sid]})
    assert archived["done"] == [sid]
    page.reload()
    archive_group = page.get_by_role("button", name="Archived (1)", exact=True)
    expect(archive_group).to_be_visible()
    expect(recent_row).to_have_count(0)
    expect(pinned_row).to_be_visible()

    restored = smoke._api(port, "POST", "/api/sessions/bulk", {"action": "unarchive", "ids": [sid]})
    assert restored["done"] == [sid]
    page.reload()
    expect(recent_row).to_be_visible()
    expect(archive_group).to_have_count(0)

    archived = smoke._api(port, "POST", "/api/sessions/bulk", {"action": "archive", "ids": [sid]})
    assert archived["done"] == [sid]
    page.reload()
    archive_group.click()
    recent_row.click()
    page.locator("textarea").first.fill("Continue the archived conversation")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(archive_group).to_have_count(0)
    expect(page.get_by_text("Today", exact=True)).to_be_visible()
    expect(recent_row).to_be_visible()
    sessions = smoke._api(port, "GET", "/api/sessions?project_slug=default")
    assert next(row for row in sessions if row["id"] == sid)["archived"] is False


@pytest.mark.parametrize('failure', ['disconnect', 'http503', 'http503_json_body'])
def test_env_read_failure_retry_dirty_save(app, failure):
    """① 首拉失败 → 不 PATCH；重试 → 脏编辑保存且 PATCH 是每键 CAS 载荷。

    settings-integrity 新契约：env 视图/保存走专用端点 GET/PATCH
    /api/settings/env（每键 version token CAS），不再整文档 PUT
    /api/settings——「不覆写其他设置」由 PATCH 语义天然保证（updates 只含
    变更键），断言打在 PATCH body 与服务端终态（env 只改 UX_SEED、
    notifications 等其它设置原样保留）。
    三种失败形态不变：断连 / 503 非 JSON body / 503 JSON body。GET env
    非 2xx → 行锁定，绝不发 PATCH（错误体绝不会被当成视图重放）。
    """
    from playwright.sync_api import expect

    page, port, base = app
    settings = smoke._api(port, 'GET', '/api/settings')
    settings['notifications'] = {'kinds_schema': 2}
    settings['env'] = {'UX_SEED': 'original'}
    smoke._api(port, 'PUT', '/api/settings', settings)
    patches = []
    broken = True

    def intercept(route):
        if route.request.method == 'GET' and broken:
            if failure == 'disconnect':
                route.abort()
            else:
                body = '{"detail": "boom"}' if failure == 'http503_json_body' else 'env unavailable'
                route.fulfill(status=503, body=body)
            return
        if route.request.method == 'PATCH':
            patches.append(route.request.post_data_json)
        route.continue_()

    page.goto(base + '/settings/security/hooks')
    env_tab = page.get_by_role('button', name='Env Vars', exact=True)
    expect(env_tab).to_be_visible()
    page.route('**/api/settings/env', intercept)
    env_tab.click()
    save = page.get_by_test_id('env-save')
    expect(page.get_by_test_id('env-retry')).to_be_visible()
    expect(save).to_be_disabled()
    expect(page.get_by_test_id('env-add')).to_be_disabled()
    assert patches == []
    broken = False
    page.get_by_test_id('env-retry').click()
    value = page.get_by_test_id('env-value-0')
    expect(value).to_have_value('original')
    expect(save).to_be_disabled()
    value.fill('edited')
    # 重试成功后页面 GET env 拿到的 version token（无写入发生，测试侧同值）
    token = smoke._api(port, 'GET', '/api/settings/env')['entries']['UX_SEED']['version']
    assert isinstance(token, str) and token
    save.click()
    expect(page.get_by_test_id('env-status')).to_have_text('Saved')
    expect(save).to_be_disabled()
    assert len(patches) == 1, '失败的首次加载绝不能触发 PATCH；成功保存恰一次'
    assert patches[0] == {'updates': [
        {'key': 'UX_SEED', 'version': token, 'value': 'edited'},
    ]}, 'PATCH 必须是每键 CAS 载荷（key+version+value）'
    after = smoke._api(port, 'GET', '/api/settings')
    assert after['env'] == {'UX_SEED': 'edited'}
    assert after['notifications'] == {'kinds_schema': 2}, 'PATCH 只动 env，其它设置原样'


def test_workflow_create_and_delete(app):
    """② 步骤编辑器建 2 步工作流 + 自建删除走确认弹窗 + 服务端节点顺序校验。"""
    from playwright.sync_api import expect

    page, port, base = app
    page.goto(base + '/settings/agents/workflows')
    builtin = page.get_by_text('Built-in', exact=True).first
    expect(builtin).to_be_visible()
    expect(builtin.locator('..').get_by_role('button', name='delete', exact=True)).to_have_count(0)
    page.get_by_placeholder('name (overrides').fill('Ordered UX recipe')
    page.get_by_role('button', name='+ Add step').click()
    for i, title in enumerate(['Collect', 'Summarize']):
        page.get_by_placeholder('Step name').nth(i).fill(title)
        page.get_by_placeholder('Execution requirement').nth(i).fill(title + ' data')
    with page.expect_response(lambda r: r.url == base + '/api/workflows' and r.request.method == 'POST') as created:
        page.get_by_role('button', name='Create', exact=True).click()
    assert created.value.ok and created.value.json()['ok']
    wid = created.value.json()['workflow']['id']
    path = f'/api/workflows/{wid}'
    wf = smoke._api(port, 'GET', path)['workflow']
    dsl = wf['dsl']
    first, second = dsl['nodes']
    assert [first['goal'], second['goal']] == ['Collect data', 'Summarize data']
    assert dsl['entry'] == first['id'] and dsl['edges'] == [{'from': first['id'], 'to': second['id']}]
    assert smoke._api(port, 'POST', '/api/workflows/dry-run', {'dsl': dsl})['ok']
    # 服务端顺序校验：把边反过来（s2→s1）→ dry-run 可达性检查必须抓到 s2 悬空
    rev = {'entry': dsl['entry'], 'nodes': dsl['nodes'],
           'edges': [{'from': second['id'], 'to': first['id']}]}
    dr = smoke._api(port, 'POST', '/api/workflows/dry-run', {'dsl': rev})
    assert second['id'] in dr['unreachable'], dr
    delete = page.get_by_text('Ordered UX recipe', exact=True).locator('..').get_by_role('button', name='delete')
    deletes = []
    page.on('request', lambda r: deletes.append(r.url) if r.method == 'DELETE' else None)
    delete.click()
    dialog = page.get_by_role('dialog', name=re.compile('Delete workflow'))
    # 确认弹窗带名称（标题）+ 说明（正文：版本/DSL 永久删除、历史 run 保留）
    expect(dialog.get_by_text('Ordered UX recipe')).to_be_visible()
    expect(dialog.get_by_text('Past runs are kept.', exact=False)).to_be_visible()
    dialog.get_by_role('button', name='Cancel').click()
    expect(dialog).to_have_count(0)
    assert deletes == []
    delete.click()
    dialog.get_by_role('button', name='Delete').click()
    expect(delete).to_have_count(0)
    assert deletes == [base + path]
    assert wid not in {w['id'] for w in smoke._api(port, 'GET', '/api/workflows')}



@pytest.mark.parametrize('width', [390, 1440])
def test_workflow_studio_responsive_actions(app, width):
    from playwright.sync_api import expect

    page, port, base = app
    page.set_viewport_size({'width': width, 'height': 720})
    nodes = [{'id': 'step', 'type': 'step', 'agent': 'dev', 'goal': 'Reply with OK'}]
    dsl = {'entry': 'step', 'nodes': nodes, 'edges': []}
    ids = {}
    long_name = 'Studio B ' + 'Long workflow name ' * 8
    for name in ('Studio A', long_name):
        ids[name] = smoke._api(port, 'POST', '/api/workflows', {
            'name': name, 'dsl': dsl,
        })['workflow']['id']
    page.goto(f"{base}/workflows#wf={ids['Studio A']}&tab=design")
    main = page.get_by_role('main')
    run = main.get_by_role('button', name='Review and run', exact=True)
    expect(run).to_be_visible()

    def assert_run_in_viewport():
        box = run.bounding_box()
        assert box and 0 <= box['x'] < box['x'] + box['width'] <= width, box
        assert 0 <= box['y'] < box['y'] + box['height'] <= 720, box
        assert main.evaluate('el => el.scrollWidth === el.clientWidth')

    assert_run_in_viewport()
    selector = main.get_by_role('combobox', name='Workflows', exact=True)
    more = main.get_by_role('button', name='More actions', exact=True)
    if width == 390:
        expect(main.get_by_placeholder('Search workflows…')).to_be_hidden()
        expect(main.get_by_role('separator', name='Resize left rail')).to_be_hidden()
        expect(selector.get_by_role('option', name='Studio A')).to_be_attached()
        selector.focus()
        selector.select_option(label=long_name)
        expect(selector).to_be_focused()
        more.press('ArrowDown')
        expect(main.get_by_role('menuitem', name='Dev session')).to_be_focused()
        page.keyboard.press('ArrowDown')
        expect(main.get_by_role('menuitem', name='Import from session')).to_be_focused()
        page.keyboard.press('Escape')
        expect(more).to_be_focused()
        expect(more).to_have_attribute('aria-expanded', 'false')
    else:
        expect(selector).to_be_hidden()
        expect(more).to_be_hidden()
        expect(main.get_by_role('separator', name='Resize left rail')).to_be_visible()
        expect(main.get_by_role('separator', name='Resize inspector')).to_be_visible()
        main.get_by_placeholder('Search workflows…').fill('Studio B')
        main.get_by_role('button', name=re.compile('Studio B')).click()

    page.wait_for_function("id => new URLSearchParams(location.hash.slice(1)).get('wf') === id", arg=ids[long_name])
    assert_run_in_viewport()
    for action in ('Dev session', 'Import from session'):
        if width == 390:
            more.click()
            main.get_by_role('menuitem', name=action, exact=True).click()
            return_target = more
        else:
            return_target = main.get_by_role('button', name=action, exact=True)
            return_target.press('Enter')
        dialog = main.get_by_role('dialog', name=re.compile(f'^{action}'))
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role('button', name=re.compile('^Close'))).to_be_focused()
        page.keyboard.press('Escape')
        expect(dialog).to_be_hidden()
        expect(return_target).to_be_focused()

    posts = []
    page.on('request', lambda req: posts.append(req.post_data_json)
            if req.method == 'POST' and req.url == base + '/api/workflow_runs' else None)
    run.click()
    confirmation = main.get_by_role('dialog', name='Review workflow run')
    expect(confirmation.get_by_text(f'{long_name.strip()} · v1')).to_be_visible()
    confirm = confirmation.get_by_role('button', name='Confirm and run')
    expect(confirm).to_be_enabled()
    assert posts == []
    with page.expect_response(lambda res: res.request.method == 'POST' and res.url == base + '/api/workflow_runs') as response:
        confirm.click()
    result = response.value.json()
    assert response.value.ok and result['ok']
    run_id = result['run']['id']
    page.wait_for_function("id => new URLSearchParams(location.hash.slice(1)).get('run') === id", arg=run_id)
    assert posts == [{'workflow_id': ids[long_name], 'expected_version': 1, 'context_override': {}}]
    assert smoke._api(port, 'GET', f'/api/workflow_runs/{run_id}')['run']['workflow_id'] == ids[long_name]


@pytest.mark.parametrize('width', [390, 1440])
def test_workflow_studio_isolates_run_selection(app, width):
    from time import monotonic
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import expect

    page, _, base = app
    page.set_viewport_size({'width': width, 'height': 900})
    page.add_init_script("""
    window.studioHistory = [];
    const replace = history.replaceState.bind(history);
    history.replaceState = (state, title, url) => {
      if (typeof url === 'string') window.studioHistory.push(url);
      return replace(state, title, url);
    };
    """)
    workflows = [
        {'id': f'audit-{key}', 'name': f'Audit {key.upper()}', 'version': 1,
         'dsl': {'nodes': [], 'edges': []}}
        for key in ('a', 'b')
    ]
    run_a = {'id': 'audit-run-a', 'workflow_id': 'audit-a', 'status': 'paused', 'steps': [],
             'context_override': {'audit_source': 'A only'}}
    run_b = {'id': 'beta-run-b', 'workflow_id': 'audit-b', 'status': 'paused', 'steps': []}
    list_requests = {'audit-a': [], 'audit-b': []}
    sockets = {'audit-run-a': [], 'beta-run-b': []}
    actions = []
    page.route('**/api/workflows', lambda route: route.fulfill(json=workflows))

    def list_runs(route):
        query = parse_qs(urlsplit(route.request.url).query)
        wid = query.get('workflow_id', [None])[0]
        if wid in list_requests:
            list_requests[wid].append(route)
        else:
            route.fulfill(json=[])

    def open_run(ws):
        run_id = urlsplit(ws.url).path.rsplit('/', 1)[-1]
        sockets[run_id].append(ws)

    def send_snapshot(ws, run):
        ws.send(json.dumps({'event': 'run.snapshot', 'run': run, 'events': []}))

    def record_action(route):
        actions.append(route.request.url)
        route.fulfill(json={'ok': True})

    page.route(re.compile(r'/api/workflow_runs(?:\?.*)?$'), list_runs)
    page.route(re.compile(r'/api/workflow_runs/(?:audit-run-a|beta-run-b)/cancel$'), record_action)
    page.route_web_socket('**/api/ws/runs/*', open_run)

    def take(pending):
        # The request event can arrive before its route handler. Pump Playwright
        # until the handler hands the test the actual route, then control delivery.
        deadline = monotonic() + 5
        while not pending and monotonic() < deadline:
            page.wait_for_timeout(10)
        assert pending, 'Expected intercepted request or WebSocket'
        return pending.pop(0)

    page.goto(base + '/workflows#wf=audit-a&tab=run&run=audit-run-a')
    take(list_requests['audit-a']).fulfill(json=[run_a])
    socket_a = take(sockets['audit-run-a'])
    send_snapshot(socket_a, run_a)
    abort = page.get_by_role('button', name='Abort', exact=True)
    expect(abort).to_be_visible()

    selector = page.get_by_role('combobox', name='Workflows', exact=True)

    def select_workflow(label):
        if width == 390:
            selector.select_option(label=label)
        else:
            page.get_by_role('button', name=label).click()

    select_workflow('Audit B')
    first_b = take(list_requests['audit-b'])
    page.get_by_role('button', name='Run', exact=True).first.click()
    # Give the automatic selection effect a completed React commit while B is pending.
    page.wait_for_function("new URLSearchParams(location.hash.slice(1)).get('tab') === 'run'")
    history = page.evaluate('window.studioHistory')
    assert not any('wf=audit-b' in url and 'run=audit-run-a' in url for url in history), history
    expect(abort).to_have_count(0)
    expect(page.get_by_role('status').filter(has_text='Loading workflow runs')).to_be_visible()
    assert not sockets['audit-run-a']

    # Failed lists never fall back to A. A fresh B request may include a stale row.
    first_b.fulfill(status=503, json={'detail': 'unavailable'})
    expect(page.get_by_role('status').filter(has_text='Could not load workflow runs.')).to_be_visible()
    page.get_by_role('button', name='Retry', exact=True).click()
    stale_b = take(list_requests['audit-b'])
    select_workflow('Audit A')
    stale_a = take(list_requests['audit-a'])
    # A hash with no run resets the prior run. Resolve the newest request first.
    page.evaluate("location.hash = 'wf=audit-b&tab=run'")
    take(list_requests['audit-b']).fulfill(json=[run_a, run_b])
    socket_b = take(sockets['beta-run-b'])
    stale_a.fulfill(json=[run_a])
    stale_b.fulfill(json=[])
    expect(page.get_by_text('#beta', exact=True).filter(visible=True)).to_be_visible()
    expect(page.get_by_text('#audi', exact=True)).to_have_count(0)
    expect(abort).to_have_count(0)
    expect(page.get_by_role('status').filter(has_text='Loading run details').filter(visible=True).first).to_be_visible()
    # The requested id can match while the payload belongs to another workflow.
    send_snapshot(socket_b, {**run_a, 'id': 'beta-run-b'})
    expect(page.get_by_role('status').filter(has_text='This run is unavailable for this workflow.').first).to_be_visible()
    expect(abort).to_have_count(0)
    send_snapshot(socket_b, run_b)
    expect(abort).to_be_visible()
    assert actions == []
    with page.expect_response(lambda res: res.url.endswith('/beta-run-b/cancel')):
        abort.click()
    assert actions == [base + '/api/workflow_runs/beta-run-b/cancel']
    history = page.evaluate('window.studioHistory')
    assert not any('wf=audit-b' in url and 'run=audit-run-a' in url for url in history), history


def test_workflow_delete_rejection(app):
    """② 删除被服务端拒绝：行内反馈 + 定义仍在。

    已知缺口（如实上报，不在本测试强行断言为理想行为）：失败后确认弹窗
    不自动关闭——行内错误先被半透明遮罩盖住，且点 Cancel 会把 delError
    一并清掉。此处钉住「错误文本存在于行内 + 服务端真源未删 + 删除按钮
    退出 Deleting… 态可重试」这一现实契约。
    """
    from playwright.sync_api import expect

    page, port, base = app
    wf = smoke._api(port, 'POST', '/api/workflows', {'name': 'Locked UX recipe', 'steps': [{'id': 'a', 'title': 'Collect'}]})['workflow']
    path = '/api/workflows/' + wf['id']
    page.goto(base + '/settings/agents/workflows')
    delete = page.get_by_text('Locked UX recipe', exact=True).locator('..').get_by_role('button', name='delete')
    dialog = page.get_by_role('dialog', name=re.compile('Delete workflow'))
    delete.click()
    page.route(base + path, lambda r: r.fulfill(json={'ok': False, 'error': 'locked by policy'}), times=1)
    dialog.get_by_role('button', name='Delete').click()
    expect(page.get_by_text('Delete failed: locked by policy')).to_be_visible()
    expect(delete).to_have_text('delete', timeout=10_000)  # Deleting… 已退出，可重试
    assert smoke._api(port, 'GET', path)['ok']


def test_workflow_draft_roundtrip_and_bad_node(app):
    """③ 步骤/JSON 双模式往返不丢草稿；坏节点提示定位到步骤且切换被拒。"""
    from playwright.sync_api import expect

    page, _, base = app
    page.goto(base + '/settings/agents/workflows')
    name_input = page.get_by_placeholder('name (overrides')
    desc_input = page.get_by_placeholder('description', exact=True)
    goal = page.get_by_placeholder('Execution requirement')
    name_input.fill('Draft keep')
    desc_input.fill('Draft description')
    goal.fill('keep this draft')
    advanced = page.get_by_role('button', name='Advanced JSON')
    steps = page.get_by_role('button', name='Step editor')
    advanced.click()
    editor = page.locator('textarea[spellcheck=false]')
    draft = json.loads(editor.input_value())
    assert draft['name'] == 'Draft keep' and draft['description'] == 'Draft description'
    steps.click()
    expect(goal).to_have_value('keep this draft')
    expect(name_input).to_have_value('Draft keep')
    expect(desc_input).to_have_value('Draft description')
    advanced.click()
    draft = json.loads(editor.input_value())
    draft['nodes'].append(None)
    bad = json.dumps(draft)
    editor.fill(bad)
    expect(page.get_by_text('Step 2 must be a node with a non-empty id.')).to_be_visible()
    expect(page.get_by_role('button', name='Create', exact=True)).to_be_disabled()
    steps.click()
    expect(editor).to_have_value(bad)
    expect(page.get_by_text('The node of step 2 cannot be represented in the step editor.')).to_be_visible()
    # 切换被拒不降级：名称/描述草稿仍在，等用户修好 JSON
    expect(name_input).to_have_value('Draft keep')
    expect(desc_input).to_have_value('Draft description')


def test_task_phases_badge_and_keyboard(app):
    """④ 三档分组徽标 + parked 等待项归组；⑤ 标题按钮键盘可达 + 弹窗焦点契约。"""
    from playwright.sync_api import expect

    page, port, base = app
    smoke._api(port, 'POST', '/api/schedule/tasks', {
        'name': 'Future UX task', 'target': {'type': 'prompt', 'prompt': 'hi'},
        'schedule': {'kind': 'interval', 'minutes': 60},
    })
    assert smoke._api(port, 'GET', '/api/tasks/counts')['counts']['phases']['scheduled'] == 1
    page.goto(base)
    smoke._open_running_tab(page)
    tab = page.get_by_role('tab', name=re.compile('^Running'))
    expect(tab).to_have_attribute('title', re.compile('0 running · 0 waiting for you · 1 scheduled'), timeout=15_000)
    expect(tab.get_by_text('Scheduled 1')).to_be_visible()
    expect(page.get_by_test_id('tasks-overview-phase-running')).to_have_count(0)
    ask._send(page, 'Ask me which installation target to use')
    ask._card(page).wait_for(timeout=30_000)
    smoke._open_running_tab(page)
    page.get_by_test_id('tasks-overview-panel').get_by_role('button', name='Refresh').click()
    waiting = page.get_by_test_id('tasks-overview-phase-waiting').locator('..')
    expect(waiting.get_by_test_id('tasks-overview-item-turn')).to_be_visible(timeout=15_000)
    expect(tab.get_by_text('Waiting for you 1')).to_be_visible(timeout=15_000)
    scheduled = page.get_by_test_id('tasks-overview-phase-scheduled').locator('..')
    row = scheduled.get_by_test_id('tasks-overview-item-schedule')
    title = row.get_by_role('button', name=re.compile('Future UX task'))
    stop = row.get_by_test_id('tasks-overview-stop-schedule')
    title.focus()
    page.keyboard.press('Tab')
    expect(stop).to_be_focused()
    page.keyboard.press('Enter')
    dialog = page.get_by_role('dialog', name='Pause this schedule?')
    cancel = dialog.get_by_role('button', name='Cancel')
    confirm = dialog.get_by_role('button', name='Pause')
    expect(cancel).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(confirm).to_be_focused()
    page.keyboard.press('Tab')
    expect(cancel).to_be_focused()
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(stop).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(title).to_be_focused()
    page.keyboard.press('Enter')
    expect(page).to_have_url(re.compile(r'/scheduled/?$'))


def test_moved_artifact_requires_explicit_relink(app, tmp_path):
    """Real hover, preview and cancel leave both registrations untouched."""
    from urllib.parse import urlsplit

    from playwright.sync_api import expect

    from ginno_runtime import artifacts

    page, port, base = app
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    sid = smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'Moved artifact fixture', 'workspace': str(workspace),
    })['id']
    vault = tmp_path / 'vault'
    smoke._api(port, 'PUT', '/api/kb/wiki/config', {'vault_path': str(vault), 'enabled': False})
    name = 'Acceptance report.md'
    source = workspace / name
    original = b'# Original report body\n'
    source.write_bytes(original)
    artifact = artifacts.add_artifact('default', 'file', name, str(source), sid)
    file_id = smoke._api(port, 'POST', '/api/files/ensure-registered', {
        'session_id': sid, 'path': str(source), 'name': name,
    })['file']['id']
    target = vault / 'Z original' / name
    unrelated = vault / 'A unrelated' / name
    target.parent.mkdir(parents=True)
    unrelated.parent.mkdir()
    unrelated.write_bytes(b'# Different report body\n')
    source.rename(target)
    artifact_url = f"/api/artifacts/{artifact['id']}"
    preview_url = f'/api/files/{file_id}/preview'
    download_url = f'/api/files/{file_id}/download'
    writes = []

    def on_request(req):
        if urlsplit(req.url).path == artifact_url and req.method == 'PUT':
            writes.append(req.post_data_json)

    def unchanged(stage):
        stored = smoke._api(port, 'GET', artifact_url)
        assert stored['ref'] == str(source), f'{stage}: artifact rebound to {stored["ref"]}'
        listing = smoke._api(port, 'GET', '/api/files')
        assert next(f for f in listing if f['id'] == file_id)['path'] == str(source.resolve())
        assert writes == []

    page.on('request', on_request)
    page.goto(base)
    page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
    page.evaluate('sid => window.__ginnoOpenSession(sid)', sid)
    page.get_by_role('tab', name=re.compile('^Artifacts')).click()
    name_label = page.get_by_text(name, exact=True).first
    with page.expect_response(lambda res: urlsplit(res.url).path == artifact_url + '/metadata') as hover:
        name_label.hover()
    unchanged('hover')
    assert hover.value.json()['file']['id'] == file_id
    assert hover.value.json()['exists'] is False

    # A missing file stays in the panel. Check its registration and offer a
    # read-only retry without opening a broken preview or choosing a new path.
    previews = []
    page.on("request", lambda req: previews.append(req.url) if urlsplit(req.url).path == preview_url else None)
    with page.expect_response(lambda res: urlsplit(res.url).path == artifact_url + '/metadata') as checked:
        name_label.click()
    assert checked.value.json()['exists'] is False
    retry = page.get_by_role('button', name='Retry reading', exact=True)
    expect(retry).to_be_visible()
    with page.expect_response(lambda res: urlsplit(res.url).path == artifact_url + '/metadata') as retried:
        retry.click()
    assert retried.value.json()['exists'] is False
    assert previews == []
    unchanged('read-only retry')

    row = page.locator(f'[data-artifact-row="{artifact["id"]}"]')
    row.get_by_role('button', name='Artifact details', exact=True).click()
    card = page.get_by_role('dialog', name=f'Artifact metadata: {name}')
    card.get_by_role('button', name='Relink file', exact=True).click()
    exact = card.get_by_role('radio', name=str(target.resolve()), exact=True)
    wrong = card.get_by_role('radio', name=str(unrelated.resolve()), exact=True)
    expect(exact).to_be_visible()
    expect(wrong).to_be_visible()
    expect(card.get_by_role('button', name='Confirm relink')).to_be_disabled()
    wrong.check()
    card.get_by_role('button', name='Cancel', exact=True).click()
    unchanged('cancel')

    card.get_by_role('button', name='Relink file', exact=True).click()
    exact.check()
    with page.expect_response(lambda res: urlsplit(res.url).path == artifact_url and res.request.method == 'PUT') as saved:
        card.get_by_role('button', name='Confirm relink').click()
    assert saved.value.ok and saved.value.json()['artifact']['id'] == artifact['id']
    assert writes == [{'relink': {
        'path': str(target.resolve()), 'expected_ref': str(source), 'expected_file_id': file_id,
    }}]
    expect(retry).to_have_count(0)
    expect(row.get_by_text(str(target.resolve()), exact=True)).to_be_visible()
    card.get_by_title('Close', exact=True).click()

    with page.expect_response(lambda res: urlsplit(res.url).path == preview_url) as opened:
        row.get_by_text(name, exact=True).click()
    assert opened.value.status == 200 and opened.value.json()['file']['id'] == file_id
    expect(page.get_by_text('Original report body', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    row.hover()
    with page.expect_response(lambda res: urlsplit(res.url).path == download_url) as download:
        row.get_by_title('Save to Downloads', exact=True).click()
    assert download.value.status == 200 and download.value.body() == original
    assert len(writes) == 1
    print(json.dumps({'same_name_candidates': 2, 'wrong_relinks': 0,
                      'explicit_writes': len(writes), 'file_id': file_id,
                      'artifact_id': artifact['id'], 'original_bytes': True}))


def test_relinkable_artifacts_survive_runtime_restart(tmp_path):
    from urllib.request import urlopen

    from ginno_runtime import artifacts

    smoke._require_runtime()
    workspace = tmp_path / 'workspace'
    moved = tmp_path / 'moved'
    workspace.mkdir()
    moved.mkdir()
    records = []
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        sid = smoke._api(port, 'POST', '/api/sessions', {
            'project_slug': 'default', 'title': 'Restart relink fixture', 'workspace': str(workspace),
        })['id']
        for kind, name, registered in [
            ('file', 'registered.md', True), ('image', 'registered.png', True),
            ('file', 'unregistered.md', False),
        ]:
            source = workspace / name
            body = f'original bytes for {name}'.encode()
            source.write_bytes(body)
            artifact = artifacts.add_artifact('default', kind, name, str(source), sid)
            file_id = None
            if registered:
                file_id = smoke._api(port, 'POST', '/api/files/ensure-registered', {
                    'session_id': sid, 'path': str(source), 'name': name,
                })['file']['id']
            destination = source.rename(moved / name)
            stored = smoke._api(port, 'GET', f"/api/artifacts/{artifact['id']}")
            assert stored['ref'] == str(source)
            records.append((artifact['id'], source, destination, file_id, body))
    finally:
        smoke._stop(proc, log)

    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        stored = {a['id']: a for a in smoke._api(port, 'GET', f'/api/artifacts?session_id={sid}')}
        assert set(stored) == {record[0] for record in records}
        for artifact_id, source, destination, file_id, body in records:
            assert stored[artifact_id]['ref'] == str(source)
            endpoint = f'/api/artifacts/{artifact_id}'
            meta = smoke._api(port, 'GET', endpoint + '/metadata')
            assert meta['exists'] is False and (meta['file'] or {}).get('id') == file_id
            result = smoke._api(port, 'PUT', endpoint, {'relink': {
                'path': str(destination), 'expected_ref': str(source), 'expected_file_id': file_id,
            }})
            assert result['ok'] and result['artifact']['id'] == artifact_id
            entry = smoke._api(port, 'GET', endpoint + '/metadata')['file']
            assert file_id is None or entry['id'] == file_id
            with urlopen(f"http://127.0.0.1:{port}/api/files/{entry['id']}/download", timeout=5) as response:
                assert response.status == 200 and response.read() == body
        print(json.dumps({'restart_retained': len(stored), 'relinked': len(records),
                          'original_ids': sum(record[3] is not None for record in records), 'original_bytes': True}))
    finally:
        smoke._stop(proc, log)


@pytest.fixture
def file_action_app(tmp_path, monkeypatch, request):
    # Both launch styles resolve to a harmless local executable. No real OS UI
    # is opened even if the client unexpectedly calls the launcher in this test.
    import os

    launchers = tmp_path / 'launchers'
    launchers.mkdir()
    for name in ('open', 'xdg-open', 'explorer', 'cmd'):
        executable = launchers / name
        executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$GINNO_TEST_FILE_LAUNCHES"\n', encoding='utf-8')
        executable.chmod(0o700)
    monkeypatch.setenv('PATH', str(launchers) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('GINNO_TEST_FILE_LAUNCHES', str(tmp_path / 'launches.log'))
    monkeypatch.setenv('GINNO_DOWNLOADS', str(tmp_path / 'Downloads'))
    return request.getfixturevalue('app')


def _file_test_session(port, tmp_path):
    return smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'File actions fixture', 'workspace': str(tmp_path),
    })['id']


def _open_file_test_session(page, base, sid):
    page.goto(base)
    page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
    page.evaluate('sid => window.__ginnoOpenSession(sid)', sid)


@pytest.mark.parametrize(('label', 'action'), [
    ('Open with system app', 'open-external'), ('Reveal in Finder', 'reveal'),
    ('Save to Downloads', 'save-to-downloads'), ('Save to Downloads', 'download'),
], ids=['system-open', 'finder', 'desktop-save', 'browser-download'])
def test_artifact_file_actions_report_reasons_and_retry(file_action_app, tmp_path, label, action, record_property):
    from urllib.parse import urlsplit

    from ginno_runtime import artifacts
    from playwright.sync_api import expect

    page, port, base = file_action_app
    if action == 'save-to-downloads':
        page.add_init_script('Object.defineProperty(navigator, "userAgent", {value: "AppleWebKit"})')
    sid = _file_test_session(port, tmp_path)
    source = tmp_path / 'Action fixture.md'
    body = b'# Isolated file action fixture\n'
    source.write_bytes(body)
    artifact = artifacts.add_artifact('default', 'file', source.name, str(source), sid)
    entry = smoke._api(port, 'POST', '/api/files/ensure-registered', {
        'session_id': sid, 'path': str(source), 'name': source.name,
    })['file']
    endpoint = f'/api/files/{entry["id"]}/{action}'
    requests = []
    page.on('request', lambda req: requests.append(req.method) if urlsplit(req.url).path == endpoint else None)
    _open_file_test_session(page, base, sid)
    page.get_by_role('tab', name=re.compile('^Artifacts')).click()
    row = page.locator(f'[data-artifact-row="{artifact["id"]}"]')
    button = row.get_by_title(label, exact=True)
    outcomes = []

    def notice(reason):
        text = f'{label} failed for “{source.name}”. {reason}'
        alert = page.get_by_role('alert').filter(has_text=text)
        expect(alert).to_have_count(1)
        expect(alert).to_be_visible()
        alert.get_by_role('button').click()
        expect(alert).to_have_count(0)

    def failed_click(reason, *, status=None, aborted=False):
        before = len(requests)
        row.hover()
        if aborted:
            with page.expect_event('requestfailed', predicate=lambda req: urlsplit(req.url).path == endpoint):
                button.click()
        else:
            with page.expect_response(lambda res: urlsplit(res.url).path == endpoint) as response:
                button.click()
            assert response.value.status == status
        notice(reason)
        assert requests[before:] == ['GET' if action == 'download' else 'POST']
        outcomes.append({'status': status or 'disconnect', 'requests': 1, 'notices': 1})

    # Real runtime: the registry still resolves the ID after the file moves.
    backup = source.with_suffix('.held')
    source.rename(backup)
    try:
        failed_click('The file has been moved or deleted.', status=404 if action == 'download' else 200)
    finally:
        backup.rename(source)
    # A real file with a panel entry and no file registration must give a
    # reason, and must not start any business request.
    unregistered = tmp_path / 'Unregistered fixture.md'
    unregistered.write_bytes(body)
    unregistered_artifact = artifacts.add_artifact('default', 'file', unregistered.name, str(unregistered), sid)
    _open_file_test_session(page, base, sid)
    page.get_by_role('tab', name=re.compile('^Artifacts')).click()
    unregistered_row = page.locator(f'[data-artifact-row="{unregistered_artifact["id"]}"]')
    unregistered_row.hover()
    metadata = f'/api/artifacts/{unregistered_artifact["id"]}/metadata'
    metadata_calls = []

    def observe_metadata(req):
        parsed = urlsplit(req.url)
        if parsed.path == metadata and 'include_schema=false' in parsed.query:
            metadata_calls.append(req.url)

    page.on('request', observe_metadata)
    before = len(requests)
    with page.expect_response(lambda res: urlsplit(res.url).path == metadata and 'include_schema=false' in res.url) as lookup:
        unregistered_row.get_by_title(label, exact=True).click()
    info = lookup.value.json()
    assert info['ok'] is True and info['exists'] is True and info['file'] is None
    alert = page.get_by_role('alert').filter(has_text=f'{label} failed for “{unregistered.name}”. No file record was found.')
    expect(alert).to_have_count(1)
    expect(alert).to_be_visible()
    alert.get_by_role('button').click()
    expect(alert).to_have_count(0)
    assert len(requests) == before and len(metadata_calls) == 1
    outcomes.append({'status': 'unregistered', 'metadata_requests': 1, 'requests': 0, 'notices': 1})

    if action == 'save-to-downloads':
        # Filesystem refusal from the real sidecar, provoked only inside tmp_path.
        destination = tmp_path / 'Downloads'
        destination.write_bytes(b'fixture blocks mkdir')
        try:
            failed_click('Could not write to Downloads. [Errno 17] File exists', status=200)
        finally:
            destination.unlink()
    elif action != 'download':
        failure, reason = {
            'open-external': ('Failed to launch external app: fixture permission denied',
                              'Could not launch the system application. fixture permission denied'),
            'reveal': ('Failed to open file manager: fixture permission denied',
                       'Could not launch the file manager. fixture permission denied'),
        }[action]
        refusal = lambda route: route.fulfill(json={'ok': False, 'error': failure})
        page.route('**' + endpoint, refusal)
        failed_click(reason, status=200)
        page.unroute('**' + endpoint, refusal)

    def unavailable(route):
        route.fulfill(status=503, json={'detail': {'ok': False, 'error': 'Fixture service unavailable'}})

    page.route('**' + endpoint, unavailable)
    failed_click('File request failed (HTTP 503). Fixture service unavailable', status=503)
    page.unroute('**' + endpoint, unavailable)

    def disconnect(route):
        route.abort('connectionreset')

    page.route('**' + endpoint, disconnect)
    failed_click('Could not connect to the Ginno runtime. Try again.', aborted=True)
    page.unroute('**' + endpoint, disconnect)
    before = len(requests)
    row.hover()
    if action == 'download':
        with page.expect_download() as download:
            button.click()
        assert download.value.path().read_bytes() == body
    else:
        with page.expect_response(lambda res: urlsplit(res.url).path == endpoint) as response:
            button.click()
        result = response.value.json()
        assert response.value.status == 200 and result['ok'] is True
        expect(button).to_be_enabled()
        if action == 'save-to-downloads':
            assert (tmp_path / 'Downloads' / result['name']).read_bytes() == body
    expect(page.get_by_role('alert').filter(has_text=source.name)).to_have_count(0)
    assert requests[before:] == ['GET' if action == 'download' else 'POST']
    outcomes.append({'status': 200, 'requests': 1, 'notices': 0, 'retried': True})
    record_property('file_action_outcomes', json.dumps(outcomes))


@pytest.mark.parametrize('desktop', [False, True], ids=['browser', 'desktop'])
def test_file_viewer_download_recovers_from_network_errors(file_action_app, tmp_path, desktop, record_property):
    from urllib.parse import urlsplit

    from ginno_runtime import artifacts
    from playwright.sync_api import expect

    page, port, base = file_action_app
    if desktop:
        page.add_init_script('Object.defineProperty(navigator, "userAgent", {value: "AppleWebKit"})')
    sid = _file_test_session(port, tmp_path)
    source = tmp_path / 'Viewer receipt.md'
    body = b'# Viewer fixture body\n'
    source.write_bytes(body)
    artifacts.add_artifact('default', 'file', source.name, str(source), sid)
    entry = smoke._api(port, 'POST', '/api/files/ensure-registered', {
        'session_id': sid, 'path': str(source), 'name': source.name,
    })['file']
    _open_file_test_session(page, base, sid)
    page.get_by_role('tab', name=re.compile('^Artifacts')).click()
    page.get_by_text(source.name, exact=True).first.click()
    button = page.get_by_title('Download original file', exact=True)
    viewer = page.locator('div.fixed.inset-0').filter(has=button)
    expect(viewer.get_by_role('heading', name='Viewer fixture body')).to_be_visible()
    endpoint = f'/api/files/{entry["id"]}/' + ('save-to-downloads' if desktop else 'download')
    requests = []
    page.on('request', lambda req: requests.append(req.method) if urlsplit(req.url).path == endpoint else None)

    def disconnect(route):
        route.abort('connectionreset')

    page.route('**' + endpoint, disconnect)
    button.click()
    alert = viewer.get_by_role('alert').filter(has_text='Could not connect to the Ginno runtime. Try again.')
    expect(alert).to_have_count(1)
    expect(alert).to_be_visible()
    assert len(requests) == 1
    page.unroute('**' + endpoint, disconnect)
    if desktop:
        button.click()
        expect(viewer.get_by_role('status').filter(has_text='Saved to ')).to_be_visible()
        assert (tmp_path / 'Downloads' / source.name).read_bytes() == body
    else:
        with page.expect_download() as download:
            button.click()
        assert download.value.path().read_bytes() == body
        expect(viewer.get_by_role('status').filter(has_text='Download started')).to_be_visible()
    expect(alert).to_have_count(0)
    assert requests == ['POST' if desktop else 'GET'] * 2
    record_property('viewer_download', json.dumps({'network_notices': 1, 'requests': 2, 'retry_matches_bytes': True}))


def test_file_viewer_distinguishes_image_decode_http_and_missing(app, tmp_path, record_property):
    from base64 import b64decode
    from urllib.parse import urlsplit

    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from playwright.sync_api import expect
    from test_packaged_ui_transcript_event_rows import save_messages

    page, port, base = app
    sid = _file_test_session(port, tmp_path)
    damaged = b'fixture: image could not be decoded'
    pixel = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lMsAAAAASUVORK5CYII=')
    paths = [tmp_path / 'Damaged image.png', tmp_path / 'Valid image.png']
    entries = []
    calls = []
    for idx, (path, body) in enumerate(zip(paths, [damaged, pixel], strict=True)):
        path.write_bytes(body)
        entries.append(smoke._api(port, 'POST', '/api/files/ensure-registered', {
            'session_id': sid, 'path': str(path), 'name': path.name,
        })['file'])
        calls.append({'name': 'attach_ref', 'id': f'file-call-{idx}',
                      'args': {'name': path.name, 'kind': 'file', 'ref_id': str(path)}})
    save_messages(sid, [HumanMessage(id='image-query', content='Review images'),
                        AIMessage(id='image-answer', content='Images for review', tool_calls=calls),
                        *(ToolMessage(content='Attached', tool_call_id=call['id']) for call in calls)])
    _open_file_test_session(page, base, sid)
    page.evaluate('''() => {
        window.missingImageEvents = [];
        window.addEventListener('ginno:file-missing', event => window.missingImageEvents.push(event.detail.fileId));
    }''')
    damaged_url, valid_url = [f'/api/files/{entry["id"]}/inline' for entry in entries]
    requests = []
    page.on('request', lambda req: requests.append(urlsplit(req.url).path)
            if urlsplit(req.url).path in (damaged_url, valid_url) else None)
    viewer = page.locator('div.fixed.inset-0').filter(has=page.get_by_title('Download original file', exact=True))
    damaged_chip = page.get_by_role('button', name=paths[0].name, exact=True)
    refresh = viewer.get_by_title('Refresh', exact=True)
    missing = lambda: page.evaluate('window.missingImageEvents')
    with page.expect_response(lambda res: urlsplit(res.url).path == damaged_url) as response:
        damaged_chip.click()
    assert response.value.status == 200 and response.value.body() == damaged and paths[0].read_bytes() == damaged
    decode = viewer.get_by_role('alert').filter(has_text='This image could not be decoded.')
    expect(decode).to_have_count(1)
    expect(decode).to_be_visible()
    expect(viewer.get_by_text('File deleted', exact=True)).to_have_count(0)
    assert requests == [damaged_url] and missing() == []

    def route_missing(route):
        route.fulfill(status=404, json={'detail': 'Fixture route not found'})

    page.route('**' + damaged_url, route_missing)
    refresh.click()
    expect(viewer.get_by_role('alert').filter(has_text='File request failed (HTTP 404). Fixture route not found')).to_be_visible()
    assert requests == [damaged_url] * 2 and missing() == []
    page.unroute('**' + damaged_url, route_missing)

    def disconnect(route):
        route.abort('connectionreset')

    page.route('**' + damaged_url, disconnect)
    refresh.click()
    expect(viewer.get_by_role('alert').filter(has_text='Could not connect to the Ginno runtime. Try again.')).to_be_visible()
    assert requests == [damaged_url] * 3 and missing() == []
    page.unroute('**' + damaged_url, disconnect)

    paths[0].unlink()
    with page.expect_response(lambda res: urlsplit(res.url).path == damaged_url) as response:
        refresh.click()
    assert response.value.status == 404
    expect(viewer.get_by_text('The file has been moved or deleted.', exact=True)).to_be_visible()
    assert requests == [damaged_url] * 4 and missing() == [entries[0]['id']]
    page.keyboard.press('Escape')
    with page.expect_response(lambda res: urlsplit(res.url).path == valid_url) as response:
        page.get_by_role('button', name=paths[1].name, exact=True).click()
    assert response.value.status == 200 and response.value.body() == pixel
    image = viewer.get_by_role('img', name=paths[1].name, exact=True)
    expect(image).to_be_visible()
    expect(image).to_have_js_property('naturalWidth', 1)
    assert requests == [damaged_url] * 4 + [valid_url] and missing() == [entries[0]['id']]
    download_url = f'/api/files/{entries[1]["id"]}/download'
    with page.expect_response(lambda res: urlsplit(res.url).path == download_url) as original:
        with page.expect_download() as download:
            viewer.get_by_title('Download original file', exact=True).click()
    assert original.value.headers['content-disposition'].startswith('attachment;')
    assert download.value.path().read_bytes() == pixel
    record_property('image_outcomes', json.dumps({
        'corrupt': {'status': 200, 'bytes': len(damaged), 'missing_events': 0},
        'http404': {'missing_events': 0}, 'disconnect': {'missing_events': 0},
        'actual_missing': {'status': 404, 'missing_events': 1}, 'valid_replay_natural_width': 1,
    }))
