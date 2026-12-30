"""Knowledge import, saved edits, citations, and compilation in the packaged UI."""

import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_tasks_overview import _api, _free_port, _require_runtime, _spawn, _stop, _wait_health
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


@pytest.fixture
def knowledge_app(tmp_path, monkeypatch):
    _require_runtime()
    scripts = tmp_path / 'responses.json'
    scripts.write_text('[]', encoding='utf-8')
    monkeypatch.setenv('GINNO_FAKE_LLM_SCRIPTS', str(scripts))
    port = _free_port()
    desktop_home = tmp_path / 'desktop-home'
    desktop_home.mkdir()
    with monkeypatch.context() as child_env:
        child_env.setenv('HOME', str(desktop_home))
        proc, log = _spawn(tmp_path, port)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={'width': 1400, 'height': 960})
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            yield page, port, tmp_path, scripts
            browser.close()
    finally:
        _stop(proc, log)


def _put(vault: Path, rel: str, text: str):
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def _open_kb(page, port, query=''):
    page.goto(f'http://127.0.0.1:{port}/kb{query}', wait_until='load')
    expect(page.get_by_role('heading', name='Knowledge Base', exact=True)).to_be_visible()


def _preview_import(page, path):
    page.get_by_role('textbox', name='Folder path').fill(str(path))
    page.get_by_role('button', name='Preview index scope').click()


def test_library_import_previews_scope_and_retries_without_switching(knowledge_app):
    page, port, tmp, _ = knowledge_app
    root = tmp / 'Root vault'
    for name in ('a', 'b', 'c', 'd'):
        _put(root, f'Wiki/{name}.md', f'# Root {name}')
    _put(root, 'Raw/original.md', '# Original')
    _put(root, 'Research/note.md', '# Indexed note')
    _put(root, 'sample.docx', 'not a Markdown file')
    ns = tmp / 'Existing notes'
    _put(ns, 'Project/Wiki/main.md', '# Project guide')
    _put(ns, 'Project/Raw/source.md', '# Project source')
    plain = tmp / 'Plain notes'
    _put(plain, 'simple.md', '# Simple notes')
    _open_kb(page, port)
    _preview_import(page, root)
    region = page.get_by_role('region', name='Preview index scope')
    expect(region).to_contain_text('5 Markdown notes will be indexed')
    expect(region).to_contain_text('Existing Wiki · Wiki · 4 pages')
    expect(region).to_contain_text('Raw sources · Raw · 1')
    expect(region).to_contain_text('.docx × 1')
    automatic = region.get_by_role('checkbox', name='Use relevant notes automatically in chat')
    expect(automatic).not_to_be_checked()
    with page.expect_response('**/api/kb/wiki/import') as imported:
        page.get_by_role('button', name='Connect and index').click()
    assert imported.value.json()['indexed'] == 5
    expect(page.get_by_role('button', name='Find notes')).to_be_visible()
    expect(page.get_by_text('Imported and indexed 5 pages')).to_be_visible()
    assert _api(port, 'GET', '/api/kb/wiki/stats')['auto_inject'] is False

    page.get_by_role('button', name='Manage library').click()
    page.get_by_role('button', name='Change folder').click()
    _preview_import(page, ns)
    expect(region).to_contain_text('Existing Wiki · Project/Wiki · 1 page')
    _preview_import(page, plain)
    expect(region).to_contain_text('Markdown is searchable here')
    _preview_import(page, tmp / 'missing')
    expect(page.get_by_role('alert').filter(has_text='Detection failed')).to_be_visible()
    _preview_import(page, plain)
    expect(region).to_contain_text('1 Markdown note will be indexed')
    # Disappear after preview. The real import endpoint must preserve the active library.
    _put(plain, 'simple.md', '# Another note')
    plain.rename(tmp / 'Moved notes')
    submits = []
    page.on('request', lambda request: submits.append(request.url) if request.url.endswith('/api/kb/wiki/import') else None)
    page.get_by_role('button', name='Connect and index').click()
    expect(page.get_by_role('alert').filter(has_text='The previous library is still active')).to_be_visible()
    assert len(submits) == 1
    assert _api(port, 'GET', '/api/kb/wiki/stats')['vault_path'] == str(root.resolve())
    expect(page.get_by_role('button', name=re.compile('All Pages.*5', re.I))).to_be_visible()


def test_page_preview_keeps_draft_and_updates_reading_view(knowledge_app):
    page, port, tmp, _ = knowledge_app
    root = tmp / 'vault'
    note = _put(root, 'Wiki/guide.md', '# Retention\n\nOriginal page.')
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(root)})['ok']
    _open_kb(page, port, '?page=Wiki%2Fguide.md')
    page.get_by_role('button', name='Edit', exact=True).click()
    editor = page.get_by_role('textbox', name='Edit Markdown')
    draft = '# Retention\n\nMy preserved draft.'
    editor.fill(draft)
    for _ in range(2):
        page.get_by_role('button', name='Preview', exact=True).click()
        expect(page.get_by_text('My preserved draft.', exact=True)).to_be_visible()
        page.get_by_role('button', name='Edit', exact=True).click()
        expect(editor).to_have_value(draft)
    note.write_text('# Retention\n\nAn update in Obsidian.', encoding='utf-8')
    writes = []
    page.on('request', lambda request: writes.append(request.post_data_json) if request.method == 'PUT' and request.url.endswith('/api/kb/wiki/page') else None)
    with page.expect_response(lambda r: r.url.endswith('/api/kb/wiki/page') and r.request.method == 'PUT') as rejected:
        page.get_by_role('button', name='Save', exact=True).click()
    assert rejected.value.status == 409 and len(writes) == 1
    expect(editor).to_have_value(draft)
    expect(page.get_by_role('alert').filter(has_text='The file on disk changed')).to_be_visible()
    assert 'An update in Obsidian.' in note.read_text(encoding='utf-8')
    page.get_by_text('View version on disk', exact=True).click()
    page.get_by_role('button', name='Use disk version as the new base').click()
    editor.fill(draft + '\n\nAn update in Obsidian.')
    page.get_by_role('button', name='Save', exact=True).click()
    expect(page.get_by_text('My preserved draft.', exact=True)).to_be_visible()
    expect(page.get_by_text('Saved', exact=True)).to_be_visible()
    assert len(writes) == 2 and writes[0]['if_version'] != writes[1]['if_version']


def test_wiki_citations_open_by_identity_and_report_missing_page(knowledge_app):
    page, port, tmp, scripts = knowledge_app
    vault = tmp / 'citations'
    old = _put(vault, 'Wiki/History/Rules.md', '# Retention rules\n\nKeep for 7 days.')
    current = _put(vault, 'Wiki/Current/Rules.md', '# Retention rules\n\nKeep for 30 days.')
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(vault), 'auto_inject': True})['ok']
    reply = 'Retention is 30 days.\n<ginno_citations>\nwiki|Retention rules\nwiki|Wiki/Current/Rules.md\n</ginno_citations>'
    scripts.write_text(json.dumps([{'content': reply}]), encoding='utf-8')
    sid = _api(port, 'POST', '/api/sessions', {'project_slug': 'default', 'workspace': str(vault), 'title': 'Citations'})['id']
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    page.locator('textarea').fill('Retention rules')
    page.locator('textarea').press('Enter')
    sources = page.get_by_role('button', name=re.compile(r'^Sources\b'))
    reads = []
    page.on('request', lambda request: reads.append(request.url) if '/api/kb/wiki/page?' in request.url else None)
    sources.click()
    expect(page.get_by_text('Choose a version', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Wiki/History/Rules.md')).to_be_visible()
    assert reads == []
    page.get_by_role('button', name='Retention rules', exact=True).click()
    expect(page.get_by_text('Keep for 30 days.', exact=True)).to_be_visible()
    assert 'History' not in reads[-1]
    page.reload(wait_until='load')
    expect(page.get_by_text('Keep for 30 days.', exact=True)).to_be_visible()
    page.get_by_text('Answers citing this page', exact=True).click()
    expect(page.get_by_text('Answers citing this page (1)', exact=True)).to_be_visible()
    section = page.get_by_text('Answers citing this page (1)', exact=True).locator('..')
    section.get_by_role('button', name=re.compile(r'^Citations ', re.I)).click()
    expect(page.get_by_text('Retention is 30 days.', exact=True)).to_be_visible()
    if sources.get_attribute('aria-expanded') != 'true':
        sources.click()
    expect(page.get_by_text('Choose a version', exact=True)).to_be_visible()
    current.rename(vault / 'Wiki/Current/Moved.md')
    page.get_by_role('button', name='Retention rules', exact=True).click()
    expect(page.get_by_role('alert').filter(has_text='This source was moved or removed.')).to_be_visible()
    missing = page.get_by_role('alert').filter(has_text='This source was moved or removed.')
    expect(missing.locator('..').get_by_text('Wiki/Current/Rules.md', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Search by title')).to_be_visible()
    assert old.exists()


def test_wiki_compile_preflight_start_receipt_and_noop(knowledge_app):
    page, port, tmp, scripts = knowledge_app
    vault = tmp / 'compile'
    raw = _put(vault, 'Raw/original.md', '# Original\n\nSource to preserve.')
    index = _put(vault, 'Wiki/INDEX.md', '# Handwritten directory')
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(vault)})['ok']
    scripts.write_text(json.dumps([{'content': 'WRITE_JSON ' + json.dumps({
        'compiled': {'doc': 'Raw/original.md', 'markdown': '# Synthesis\n\nA verified note.'},
    })}]), encoding='utf-8')
    _open_kb(page, port)
    compile_button = page.get_by_role('button', name='Compile pending notes')
    compile_button.click()
    expect(page.get_by_text('1 note to compile', exact=True)).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith('/api/workflow_runs') and r.request.method == 'POST') as started:
        page.get_by_role('button', name='Start compilation').click()
    rid = started.value.json()['run']['id']
    expect(page.get_by_text('1 page generated or updated, 0 failed.', exact=True)).to_be_visible(timeout=15000)
    expect(page.get_by_role('button', name='Open run details')).to_be_visible()
    assert _api(port, 'GET', f'/api/kb/wiki/compile?run_id={quote(rid)}')['report']['written']
    assert index.read_text() == '# Handwritten directory' and raw.read_text().endswith('Source to preserve.')
    page.get_by_role('button', name='Check for pending notes').click()
    expect(page.get_by_text('0 notes to compile', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Start compilation')).to_have_count(0)


def test_distill_reopens_the_same_reviewed_raw_draft(knowledge_app):
    page, port, tmp, scripts = knowledge_app
    vault = tmp / 'drafts'
    (vault / 'Wiki').mkdir(parents=True)
    (vault / 'Raw').mkdir()
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(vault)})['ok']
    scripts.write_text(json.dumps([{'content': 'Keep the records for 30 days.'}]), encoding='utf-8')
    sid = _api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'workspace': str(vault), 'title': 'Retention draft',
    })['id']
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)

    def distill():
        page.get_by_role("button", name="Session actions", exact=True).press("Enter")
        page.get_by_role('button', name='Distill to…', exact=True).click()
        with page.expect_response(lambda response: response.url.endswith('/distill')) as receipt:
            page.get_by_role('button', name=re.compile('^Save as a raw draft')).click()
        return receipt.value

    premature = distill()
    assert premature.status == 409 and premature.json()['code'] == 'answer_not_ready'
    expect(page.get_by_text('Wait for the answer to finish before saving a raw draft.', exact=True)).to_be_visible()
    assert list((vault / 'Raw').glob('*.md')) == []

    page.locator('textarea').fill('How long should I keep these?')
    page.locator('textarea').press('Enter')
    expect(page.get_by_text('Keep the records for 30 days.', exact=True)).to_be_visible()
    page.wait_for_function('''async sid => {
        const state = await (await fetch('/api/running')).json();
        return state.ok && !state.sessions.some(session => session.id === sid);
    }''', arg=sid, polling=100)

    new = distill().json()
    assert new['ok'] and not new['reused']
    page.get_by_role('button', name='Open draft', exact=True).click()
    raw_status = page.get_by_text('Raw draft · awaiting compilation for search', exact=True)
    expect(raw_status).to_be_visible()
    expect(raw_status.locator('../..').get_by_text('Keep the records for 30 days.', exact=True)).to_be_visible()
    raw = vault / new['page']
    raw.write_text(raw.read_text() + '\nReviewed in Obsidian.', encoding='utf-8')
    reviewed = raw.read_bytes()
    page.get_by_role('button', name='Open source conversation', exact=True).click()
    expect(page.get_by_role('heading', name='Retention draft', exact=True)).to_be_visible()
    existing = distill().json()
    assert existing['ok'] and existing['reused'] and existing['path'] == new['path']
    assert raw.read_bytes() == reviewed

def test_narrow_reader_restores_results_drafts_and_graph(knowledge_app):
    page, port, tmp, _ = knowledge_app
    root = tmp / 'notes'
    original = '# Travel reimbursement\n\nFile reimbursement requests within ten days. [[Invoices]]'
    current = _put(root, 'Wiki/Current/Travel.md', original)
    _put(root, 'Wiki/Archive/Travel.md', '# Travel reimbursement\n\nLegacy reimbursement procedure.')
    _put(root, 'Wiki/Invoices.md', '# Invoices\n\nAttach the original invoice. [[Wiki/Current/Travel]]')
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(root)})['ok']
    page.set_viewport_size({'width': 900, 'height': 800})
    _open_kb(page, port)
    search = page.get_by_role('textbox', name='Search', exact=True)
    search.fill('reimbursement')
    search.press('Enter')
    hit = page.get_by_role('article').filter(has_text='Wiki / Current / Travel.md')
    expect(hit.locator('mark').last).to_have_text('reimbursement')
    expect(hit).to_contain_text('File reimbursement requests')
    hit.get_by_role('button').click()
    back = page.get_by_role('button', name='Back to list')
    expect(back).to_be_in_viewport()
    expect(search).to_be_hidden()
    page.get_by_role('button', name='Edit', exact=True).click()
    editor = page.get_by_role('textbox', name='Edit Markdown')
    editor.fill('# Travel reimbursement\n\nMy local changes.')
    expect(page.get_by_text('Draft saved locally.', exact=False)).to_be_visible()
    assert current.read_text() == original
    external = original + '\nReviewed in Obsidian.'
    current.write_text(external, encoding='utf-8')
    page.reload()
    page.get_by_role('button', name='Resume draft').click()
    expect(editor).to_have_value('# Travel reimbursement\n\nMy local changes.')
    expect(page.get_by_role('button', name='Save', exact=True)).to_be_disabled()
    expect(page.get_by_role('alert').filter(has_text='The file on disk changed')).to_be_visible()
    back.click()
    expect(search).to_have_value('reimbursement')
    expect(hit.get_by_role('button')).to_have_attribute('aria-current', 'true')
    hit.get_by_role('button').click()
    page.get_by_role('button', name='Discard draft').click()
    expect(page.get_by_role('button', name='Resume draft')).to_have_count(0)
    assert current.read_text() == external
    page.get_by_role('button', name='Show in graph').click()

    graph = page.get_by_role('button', name=re.compile(r'^Graph \('))
    expect(graph).to_have_attribute('aria-pressed', 'true')
    node = page.get_by_role('button', name='Invoices', exact=True)
    expect(node).to_be_visible()
    canvas = node.locator('..')
    expect(canvas.locator('line')).to_have_count(1)
    page.get_by_role('button', name='Zoom in').click()
    expect(canvas).to_have_attribute('transform', re.compile(r'scale\(1\.25\)'))
    graph_svg = canvas.locator('..')
    box = graph_svg.bounding_box()
    start_x, start_y = box['x'] + 30, box['y'] + 70
    before_pan = canvas.get_attribute('transform')
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 45, start_y + 35, steps=4)
    page.mouse.up()
    expect(canvas).not_to_have_attribute('transform', before_pan)
    page.mouse.move(start_x, start_y)
    page.mouse.wheel(0, -120)
    expect(canvas).not_to_have_attribute('transform', re.compile(r'scale\(1\.25\)'))
    page.get_by_role('button', name='Fit graph').click()
    expect(canvas).to_have_attribute('transform', re.compile(r'scale\(1\)'))
    # Exercise actual pointer gestures on the node, including a drag without opening.
    circle = node.locator('circle')
    circle.hover()
    expect(canvas.locator('line')).to_have_attribute('stroke-opacity', '0.9')
    box = circle.bounding_box()
    x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 22, y + 14, steps=4)
    page.mouse.up()
    expect(page.get_by_role('button', name='Back to graph')).to_have_count(0)
    page.get_by_role('button', name='Zoom in').click()
    page.get_by_role('button', name='Center selected node').click()
    circle.click()
    graph_back = page.get_by_role('button', name='Back to graph')
    expect(graph_back).to_be_in_viewport()
    graph_back.click()
    expect(node).to_have_attribute('aria-pressed', 'true')
    expect(canvas).to_have_attribute('transform', re.compile(r'scale\(1\.25\)'))
    expect(graph).to_have_attribute('aria-pressed', 'true')
    page.set_viewport_size({'width': 1440, 'height': 900})
    node.press('Enter')
    expect(node).to_be_in_viewport()
    expect(graph_back).to_be_in_viewport()


def test_return_to_scrolled_note_list(knowledge_app):
    page, port, tmp, _ = knowledge_app
    vault = tmp / 'long-library'
    for i in range(40):
        _put(vault, f'Wiki/{i}.md', f'# Note {i}\n\nBody {i}')
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(vault)})['indexed'] == 40
    page.set_viewport_size({'width': 900, 'height': 800})
    _open_kb(page, port)
    last = page.get_by_role('button', name=re.compile(r'^Note \d+')).last
    last.scroll_into_view_if_needed()
    before = last.bounding_box()['y']
    last.click()
    back = page.get_by_role('button', name='Back to list')
    expect(back).to_be_in_viewport()
    back.click()
    expect(last).to_be_focused()
    expect(last).to_be_in_viewport()
    assert abs(last.bounding_box()['y'] - before) < 2

def test_web_citation_archive_action_sends_url_and_opens_raw_note(knowledge_app):
    page, port, tmp, scripts = knowledge_app
    vault = tmp / 'web-vault'
    raw = 'Raw/web/docs.example.com/guide.md'
    archived_file = _put(vault, raw, '# Saved web guide\n\nContent from the web source.')
    (vault / 'Wiki').mkdir()
    assert _api(port, 'POST', '/api/kb/wiki/import', {'path': str(vault)})['ok']
    stats = _api(port, 'GET', '/api/kb/wiki/stats')
    url = 'https://docs.example.com/guide'
    reply = f'Here is the guide.\n<ginno_citations>\nweb|{url}\n</ginno_citations>'
    scripts.write_text(json.dumps([{'content': reply}]), encoding='utf-8')
    sid = _api(port, 'POST', '/api/sessions', {'project_slug': 'default', 'workspace': str(vault), 'title': 'Web archive'})['id']
    requested = []
    def archive_response(route):
        requested.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'page': raw, 'vault_id': stats['vault_id']})

    page.route('**/api/kb/wiki/archive-web', archive_response)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    # Keep the live reply visible until the user has expanded its sources.
    # Release the actual history page only then, as on a delayed connection.
    held = []
    page.route(f'**/sessions/{sid}/history?*', lambda route: held.append(route))
    page.locator('textarea').fill('Find a guide')
    page.locator('textarea').press('Enter')
    page.get_by_role('button', name=re.compile(r'^Sources\b')).click()
    archive = page.get_by_role('button', name='Archive to raw sources', exact=True)
    expect(archive).to_be_visible()
    bubble = page.locator('[data-msg-id]').filter(has=archive)
    live_id = bubble.get_attribute('data-msg-id')
    if not held:
        page.evaluate("dispatchEvent(new Event('focus'))")
        for _ in range(120):
            if held:
                break
            page.wait_for_timeout(50)
    assert held, "focus did not revalidate the current session"
    page.unroute(f'**/sessions/{sid}/history?*')
    for route in held:
        route.continue_()
    expect(page.locator('[data-msg-id]').filter(has_text='Here is the guide.')).not_to_have_attribute(
        'data-msg-id', live_id, timeout=7000,
    )
    expect(archive).to_be_visible()
    archive.click()
    assert requested == [{'url': url}]
    page.get_by_role('button', name='Open archive').click()
    expect(page.get_by_text('Content from the web source.', exact=True)).to_be_visible()
    assert archived_file.is_file()
    page.get_by_role('button', name='Back to conversation').click()
    expect(page.get_by_text('Here is the guide.', exact=True)).to_be_visible()
