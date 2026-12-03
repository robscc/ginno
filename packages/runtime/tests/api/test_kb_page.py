"""API tests for the KB page read/write/create endpoints + path safety."""

from __future__ import annotations

import pytest

from ginno_runtime.knowledge.association import reset_engines
from ginno_runtime.knowledge.indexer import reset_indexers

pytestmark = pytest.mark.api


@pytest.fixture
def cfg_vault(client, isolated_home):
    reset_indexers()
    reset_engines()
    vault = isolated_home / "vault"
    vault.mkdir()
    cfg = {
        "enabled": True,
        "vault_path": str(vault),
        "wiki_dir": "Wiki",
        "raw_dir": "Raw",
        "rescan_interval_s": 60,
        "inject_top_k": 5,
        "inject_min_score": 0.3,
    }
    assert client.put("/api/kb/wiki/config", json=cfg).json()["ok"] is True
    return vault


def test_page_create_read_update(client, cfg_vault):
    raw = "---\ntitle: A\ntags: [x]\n---\n# A\n\nhello [[B]] and [[C|see]]\n"
    c = client.post("/api/kb/wiki/page", json={"path": "notes/a.md", "raw": raw}).json()
    assert c["ok"] is True, c

    g = client.get("/api/kb/wiki/page?path=notes/a.md").json()
    assert g["ok"] and g["exists"] is True
    assert g["title"] == "A"
    assert g["tags"] == ["x"]
    assert g["links"] == ["B", "C"]  # alias stripped from link target
    assert "[[B]]" in g["raw"]

    # resolve by title
    gt = client.get("/api/kb/wiki/page?title=A").json()
    assert gt["exists"] is True and gt["path"] == "notes/a.md"

    # dangling link → create-able stub
    gd = client.get("/api/kb/wiki/page?title=NoSuchPage").json()
    assert gd["ok"] is True and gd["exists"] is False

    # update overwrites + refreshes the index
    u = client.put("/api/kb/wiki/page", json={"path": "notes/a.md", "raw": "---\ntitle: A2\n---\n# A2\n\nworld\n"}).json()
    assert u["ok"] is True
    g2 = client.get("/api/kb/wiki/page?path=notes/a.md").json()
    assert g2["title"] == "A2" and "world" in g2["raw"]
    titles = {p["title"] for p in client.get("/api/kb/wiki/list").json()["pages"]}
    assert "A2" in titles


def test_page_post_refuses_overwrite(client, cfg_vault):
    client.post("/api/kb/wiki/page", json={"path": "n.md", "raw": "# n\n"})
    r = client.post("/api/kb/wiki/page", json={"path": "n.md", "raw": "# n2\n"}).json()
    assert r["ok"] is False


def test_page_path_safety(client, cfg_vault):
    # must stay inside the vault and be a markdown file
    assert client.put("/api/kb/wiki/page", json={"path": "../escape.md", "raw": "x"}).json()["ok"] is False
    assert client.post("/api/kb/wiki/page", json={"path": "../../etc/x.md", "raw": "x"}).json()["ok"] is False
    assert client.put("/api/kb/wiki/page", json={"path": "notes/a.txt", "raw": "x"}).json()["ok"] is False
    assert client.put("/api/kb/wiki/page", json={"path": "", "raw": "x"}).json()["ok"] is False
    # the escape attempts must not have created files outside the vault
    assert not (cfg_vault.parent / "escape.md").exists()


def test_wiki_edit_conflict_uses_disk_revision(client, cfg_vault):
    path = cfg_vault / 'handbook.md'
    path.write_text('# Initial\n', encoding='utf-8')
    first = client.get('/api/kb/wiki/page', params={'path': path.name}).json()
    path.write_text('# Updated in Obsidian\n', encoding='utf-8')
    payload = {'path': path.name, 'raw': '# My unsaved draft\n', 'if_version': first['version'], 'vault': first['vault_id']}
    rejected = client.put('/api/kb/wiki/page', json=payload)
    assert rejected.status_code == 409 and rejected.json()['current']['raw'] == '# Updated in Obsidian\n'
    payload['if_version'] = rejected.json()['current']['version']
    saved = client.put('/api/kb/wiki/page', json=payload).json()
    assert saved['page']['title'] == 'My unsaved draft' and saved['page']['version'] != first['version']
    assert path.read_text() == payload['raw']


def test_concurrent_wiki_saves_claim_one_revision(client, cfg_vault):
    from concurrent.futures import ThreadPoolExecutor

    path = cfg_vault / 'note.md'
    path.write_text('# Before\n', encoding='utf-8')
    version = client.get('/api/kb/wiki/page', params={'path': path.name}).json()['version']
    def save(text):
        return client.put('/api/kb/wiki/page', json={'path': path.name, 'raw': text, 'if_version': version}).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save, ['# Window A', '# Window B'])) == [200, 409]
    assert path.read_text() in ['# Window A', '# Window B']



def test_distill_does_not_write_a_draft_from_a_live_answer(client, create_session, ws_conv, cfg_vault):
    import asyncio
    from threading import Event

    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    release = Event()

    class PausedModel(ScriptedChatModel):
        async def _astream(self, *args, **kwargs):
            async for chunk in super()._astream(*args, **kwargs):
                yield chunk
            assert await asyncio.to_thread(release.wait, 15), 'test did not release the model'

    answer = 'Keep the evidence for 30 days.'
    sid = create_session(PausedModel(scripts=[script(text=answer)]), title='Live retention guide')
    with ws_conv(sid) as conv:
        conv.invoke('How long should I keep the evidence?')
        try:
            event = conv.recv_until('token.delta', 'error')[-1]
            assert event['event'] == 'token.delta' and event['content'] == answer
            response = client.post(f'/api/sessions/{sid}/distill', json={'kind': 'kb'})
            assert response.status_code == 409
            assert response.json()['code'] == 'answer_not_ready'
            assert list(cfg_vault.glob('Raw/*.md')) == []
        finally:
            release.set()
        assert conv.recv_until('message.end', 'error')[-1]['event'] == 'message.end'


def test_repeated_distill_preserves_edited_draft(client, create_session, ws_conv, cfg_vault):
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    sid = create_session(ScriptedChatModel(scripts=[script(text='Keep the evidence for 30 days.')]), title='Retention guide')
    with ws_conv(sid) as conv:
        conv.invoke('How long should I keep the evidence?')
        assert conv.recv_until('message.end', 'error')[-1]['event'] == 'message.end'
    first = client.post(f'/api/sessions/{sid}/distill', json={'kind': 'kb'}).json()
    assert first['ok'] and not first['reused']
    draft = cfg_vault / first['page']
    assert '30 days' in draft.read_text(encoding='utf-8')
    draft.write_text(draft.read_text() + '\nHuman reviewed this.', encoding='utf-8')
    previous = draft.read_bytes()
    again = client.post(f'/api/sessions/{sid}/distill', json={'kind': 'kb'}).json()
    assert again['reused'] and again['page'] == first['page'] and draft.read_bytes() == previous
    assert client.get('/api/kb/wiki/page', params={'path': first['page']}).json()['source_session'] == sid
    assert first['page'] not in {page['path'] for page in client.get('/api/kb/wiki/list').json()['pages']}
