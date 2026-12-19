"""右栏紧凑化（ui-style.md「右侧面板」）的真实 Chromium 回归。

覆盖 2026-12 右侧面板 / 任务列表紧凑化的验收点：

* 任务行无边框；停止按钮常态可见（不是 hover 才出现），键盘 Tab 可达；
  Enter 先出薄确认，Esc 取消并把焦点还给停止按钮，且**零**停止请求；再确认
  恰好发一次 ``/api/tasks/overview/stop``。
* 会话资源摘要：``aria-expanded`` 开关键盘可切，默认展开。
* 产物：文件名是独立的键盘预览入口（Enter → preview 请求）；悬停操作键盘
  聚焦后可见；``hover: none`` 触屏环境常显；右栏 280 / 380 / 560px 三档宽度下
  页面不横向溢出，长路径被截断而不是撑出滚动。
* 页签条：自定顺序与当前选中（aria-selected）不受面板头改动影响。

隔离模型沿用 test_packaged_ui_tasks_overview（隔离 HOME + 假模型，零外部请求）。
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import pytest

import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

ORDER = ['running', 'todo', 'workflow', 'memory', 'synthesis', 'notice', 'artifacts']
STOP_URL = '/api/tasks/overview/stop'


@pytest.fixture
def app(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                yield page, port, f'http://127.0.0.1:{port}', pw
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def _prefs(page, widths: dict, order: list | None = None) -> None:
    """右栏偏好：打开 + 各页签宽度（+ 可选自定顺序），在下一次加载时生效。"""
    prefs = {'open': True, 'widths': widths}
    if order is not None:
        prefs['order'] = order
    page.evaluate("p => localStorage.setItem('ginno-right-panel', JSON.stringify(p))", prefs)


def _open_session(page, base, sid) -> None:
    page.goto(base, wait_until='load')
    page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
    page.evaluate('sid => window.__ginnoOpenSession(sid)', sid)


def _tabs(page):
    """右栏页签条上的页签（左侧智能体区也有 role=tab，必须限定到右栏）。"""
    return page.locator('aside[data-workspace-pane="details"] [role="tab"]')


def _click_tab(page, label: str) -> None:
    """点页签；窄栏放不下时它在「More panels」溢出菜单里。"""
    tabs = _tabs(page)
    tabs.first.wait_for(state='visible', timeout=20_000)
    for i in range(tabs.count()):
        t = tabs.nth(i)
        if (t.get_attribute('aria-label') or '').startswith(label):
            t.click()
            return
    page.get_by_role('button', name='More panels', exact=True).click()
    menu = _tabs(page).locator('xpath=ancestor::*[@role="tablist"][1]').locator('xpath=following-sibling::div[1]')
    menu.locator('button', has_text=label).first.click()
    tabs.filter(has_text=label).first.wait_for(state='visible', timeout=10_000)


def _edge(el) -> dict:
    return el.evaluate('el => ({x: el.getBoundingClientRect().x, w: el.getBoundingClientRect().width})')


def test_tasks_row_stop_is_direct_keyboard_reachable_and_confirmed(app, tmp_path):
    from playwright.sync_api import expect

    page, port, base, _ = app
    task = smoke._api(port, 'POST', '/api/schedule/tasks', {
        'name': 'compact right stop fixture',
        'target': {'type': 'prompt', 'prompt': 'hi'},
        'schedule': {'kind': 'interval', 'minutes': 60},
    })
    tid = task['id']
    stops: list = []
    page.on('request', lambda r: stops.append(r.post_data_json)
            if urlsplit(r.url).path == STOP_URL else None)
    sid = smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'compact right stop session', 'workspace': str(tmp_path / 'ws'),
    })['id']
    page.goto(base, wait_until='load')
    _prefs(page, {tab: 380 for tab in ORDER}, ORDER)
    page.reload(wait_until='load')
    _open_session(page, base, sid)
    smoke._open_running_tab(page)
    row = page.locator(f'[data-testid="tasks-overview-item-schedule"][data-handle-id="{tid}"]')
    row.wait_for(state='visible', timeout=15_000)

    # 行无边框：四边 border 宽度全为 0。
    border = row.evaluate(
        'el => ["Top", "Right", "Bottom", "Left"].map(s => getComputedStyle(el)["border" + s + "Width"])')
    assert border == ['0px'] * 4, border

    # 页签条：当前页签 aria-selected；面板头与列表共用 12px 左右边距。
    tab = page.locator('aside[data-workspace-pane="details"] [role="tab"][aria-selected="true"]')
    expect(tab).to_have_attribute('id', 'right-panel-tab-running')
    aside = page.locator('aside[data-workspace-pane="details"]')
    aside_x = _edge(aside)['x']
    header = page.get_by_test_id('tasks-overview-panel').locator('[data-panel-header]').first
    expect(header).to_be_visible()
    assert header.evaluate('el => getComputedStyle(el).paddingLeft') == '12px'
    assert abs(_edge(header)['x'] - aside_x) <= 1
    assert _edge(row)['x'] - aside_x >= 11, (_edge(row), aside_x)
    # 面板头高度：控件高 32 + 4 = 36（回退值）。
    assert header.evaluate('el => el.getBoundingClientRect().height') >= 36

    # 停止常态可见：不做任何 hover，按钮 opacity=1、无边框、高度 ≥ 28。
    stop = row.get_by_test_id('tasks-overview-stop-schedule')
    expect(stop).to_be_visible()
    assert stop.evaluate('el => getComputedStyle(el).opacity') == '1'
    assert stop.evaluate('el => getComputedStyle(el).borderTopWidth') == '0px'
    assert stop.evaluate('el => el.getBoundingClientRect().height') >= 28

    # 键盘：标题（导航按钮）→ Tab → 停止按钮；Enter 出薄确认。
    title = row.get_by_role('button', name=re.compile('^Open '))
    title.focus()
    expect(title).to_be_focused()
    page.keyboard.press('Tab')
    expect(stop).to_be_focused()
    page.keyboard.press('Enter')
    dialog = page.get_by_role('dialog')
    dialog.wait_for(state='visible', timeout=5_000)
    assert stops == []
    # Esc 取消：对话框关闭，焦点回到停止按钮，仍然零请求。
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(stop).to_be_focused()
    assert stops == []
    # 再 Enter → 确认：恰好一次停止请求，目标就是这一条，行随后移除。
    page.keyboard.press('Enter')
    dialog.wait_for(state='visible', timeout=5_000)
    dialog.get_by_role('button', name='Pause', exact=True).click()
    page.wait_for_function('!document.querySelector("[role=dialog]")')
    assert len(stops) == 1, stops
    assert stops[0]['id'] == tid or stops[0].get('task_id') == tid or tid in json.dumps(stops[0]), stops
    row.wait_for(state='detached', timeout=10_000)

    # 会话资源摘要：默认展开，键盘可切，焦点保持在开关上。
    toggle = page.get_by_test_id('session-resources-toggle')
    toggle.wait_for(state='visible', timeout=10_000)
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    toggle.focus()
    page.keyboard.press('Enter')
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(toggle).to_be_focused()
    page.keyboard.press('Space')
    expect(toggle).to_have_attribute('aria-expanded', 'true')


def test_artifacts_name_is_keyboard_preview_entry_and_narrow_widths(app, tmp_path):
    from playwright.sync_api import expect

    from ginno_runtime import artifacts

    page, port, base, pw = app
    # 560px 右栏要占 1280 视口的 44%：面板会按可用宽度封顶，放宽视口让三档都原样生效。
    page.set_viewport_size({'width': 1800, 'height': 900})
    workspace = tmp_path / 'workspace'
    deep = workspace / ('long-segment-' * 12) / ('another-long-segment-' * 10)
    deep.mkdir(parents=True)
    name = 'Compact report with a fairly long file name.md'
    source = deep / name
    source.write_text('# body\n')
    sid = smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'compact right artifacts', 'workspace': str(workspace),
    })['id']
    artifact = artifacts.add_artifact('default', 'file', name, str(source), sid)
    file_id = smoke._api(port, 'POST', '/api/files/ensure-registered', {
        'session_id': sid, 'path': str(source), 'name': name,
    })['file']['id']
    preview_path = f'/api/files/{file_id}/preview'
    aside_sel = 'aside[data-workspace-pane="details"]'

    # 三档窄宽栏 + 自定顺序（产物放最后）：宽度按页签生效，页面不横向溢出，
    # 长路径截断在行内。
    for width in (280, 380, 560):
        page.goto(base, wait_until='load')
        _prefs(page, {tab: width for tab in ORDER}, ORDER)
        _open_session(page, base, sid)
        _click_tab(page, 'Artifacts')
        row = page.locator(f'[data-artifact-row="{artifact["id"]}"]')
        row.wait_for(state='visible', timeout=10_000)
        aside = page.locator(aside_sel)
        assert abs(_edge(aside)['w'] - width) <= 2, (width, _edge(aside))
        expect(page.locator('aside[data-workspace-pane="details"] [role="tab"][aria-selected="true"]')).to_have_attribute(
            'id', 'right-panel-tab-artifacts')
        overflow = page.evaluate('document.documentElement.scrollWidth - window.innerWidth')
        assert overflow <= 0, (width, overflow)
        box, abox = _edge(row), _edge(aside)
        assert box['x'] + box['w'] <= abox['x'] + abox['w'] + 1, (width, box, abox)
        ref = row.locator('span.text-faint')
        if ref.count():
            assert ref.first.evaluate('el => el.scrollWidth >= el.clientWidth'), width
        header = aside.locator('[data-panel-header]').first
        assert header.evaluate('el => getComputedStyle(el).paddingLeft') == '12px'
        assert abs(_edge(header)['x'] - abox['x']) <= 1

    # 文件名 = 键盘预览入口：聚焦 → Enter → 恰好一次 preview 请求。
    row = page.locator(f'[data-artifact-row="{artifact["id"]}"]')
    previews: list = []
    page.on('request', lambda r: previews.append(r.url)
            if urlsplit(r.url).path == preview_path else None)
    preview_btn = row.get_by_test_id('artifact-preview')
    preview_btn.focus()
    expect(preview_btn).to_be_focused()
    with page.expect_response(lambda res: urlsplit(res.url).path == preview_path) as response:
        page.keyboard.press('Enter')
    assert response.value.ok
    page.keyboard.press('Escape')
    row.wait_for(state='visible')
    assert len(previews) == 1, previews

    # 悬停操作可聚焦：键盘聚焦后可见（opacity 1），且带可读名称、≥28px。
    page.mouse.move(0, 0)
    page.reload(wait_until='load')
    _open_session(page, base, sid)
    _click_tab(page, 'Artifacts')
    row = page.locator(f'[data-artifact-row="{artifact["id"]}"]')
    row.wait_for(state='visible', timeout=10_000)
    page.mouse.move(0, 0)
    row.get_by_test_id('artifact-preview').focus()
    details = row.get_by_role('button', name='Artifact details', exact=True)
    assert details.evaluate('el => getComputedStyle(el).opacity') == '0'
    page.keyboard.press('Tab')
    expect(details).to_be_focused()
    assert details.evaluate('el => getComputedStyle(el).opacity') == '1'
    for testid in ('artifact-open-external', 'artifact-reveal', 'artifact-download', 'artifact-delete'):
        btn = row.get_by_test_id(testid)
        assert (btn.get_attribute('aria-label') or '').strip(), testid
        assert btn.evaluate('el => el.getBoundingClientRect().width') >= 28, testid
    # 删除仍是确认语义：Enter 出对话框而不是直接删。
    row.get_by_test_id('artifact-delete').focus()
    page.keyboard.press('Enter')
    page.get_by_role('dialog').wait_for(state='visible', timeout=5_000)
    page.keyboard.press('Escape')
    expect(row).to_be_visible()

    # 触屏（hover: none）：不悬停、不聚焦也常显。
    ctx = pw.chromium.launch().new_context(
        has_touch=True, is_mobile=True, viewport={'width': 1500, 'height': 900})
    try:
        tpage = ctx.new_page()
        tpage.add_init_script("window.localStorage.setItem('ginno.language', 'en')")
        tpage.goto(base, wait_until='load')
        _prefs(tpage, {tab: 280 for tab in ORDER}, ORDER)
        tpage.set_viewport_size({'width': 1500, 'height': 900})
        _open_session(tpage, base, sid)
        _click_tab(tpage, 'Artifacts')
        trow = tpage.locator(f'[data-artifact-row="{artifact["id"]}"]')
        trow.wait_for(state='visible', timeout=10_000)
        assert tpage.evaluate('matchMedia("(hover: none)").matches') is True
        for testid in ('artifact-open-external', 'artifact-reveal', 'artifact-download', 'artifact-delete'):
            assert trow.get_by_test_id(testid).evaluate('el => getComputedStyle(el).opacity') == '1', testid
        assert abs(_edge(tpage.locator(aside_sel))['w'] - 280) <= 2
        assert trow.evaluate('el => el.scrollWidth <= el.clientWidth')
        buttons = trow.locator('button').evaluate_all(
            'els => els.map(el => [el.getBoundingClientRect().width, el.getBoundingClientRect().height])'
        )
        assert len(buttons) == 6 and all(min(size) >= 44 for size in buttons), buttons
        assert _edge(trow.get_by_test_id('artifact-preview'))['w'] >= 100
    finally:
        ctx.close()


def test_tab_order_and_selection_survive_panel_header_change(app, tmp_path):
    from playwright.sync_api import expect

    page, port, base, _ = app
    order = ['memory', 'artifacts', 'running', 'todo', 'workflow', 'synthesis', 'notice']
    sid = smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'compact right tabs', 'workspace': str(tmp_path / 'ws'),
    })['id']
    page.set_viewport_size({'width': 1800, 'height': 900})
    page.goto(base, wait_until='load')
    _prefs(page, {tab: 560 for tab in order}, order)
    _open_session(page, base, sid)
    tabs = _tabs(page)
    tabs.first.wait_for(state='visible', timeout=20_000)
    got = [(tabs.nth(i).get_attribute('id') or '').replace('right-panel-tab-', '')
           for i in range(tabs.count())]
    # 560px 放不下的页签进「更多」：行内页签顺序 = 自定顺序的子序列。
    # 未列出的页签（code / appPreview）追加在自定顺序之后。
    assert [t for t in got if t in order] == order[:len([t for t in got if t in order])], (got, order)
    assert got[-1] not in order or 'code' in got, got
    assert got[0] == 'memory', got
    tabs.nth(1).click()
    expect(tabs.nth(1)).to_have_attribute('aria-selected', 'true')
    assert json.loads(page.evaluate("localStorage.getItem('ginno-right-panel')"))['order'] == order
    page.reload(wait_until='load')
    tabs = _tabs(page)
    tabs.first.wait_for(state='visible', timeout=20_000)
    expect(page.locator('aside[data-workspace-pane="details"] [role="tab"][aria-selected="true"]')).to_have_attribute('id', f'right-panel-tab-{got[1]}')
