"""API integration tests for the /kb/wiki/* endpoints."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


def test_wiki_search(client, kb_vault):
    r = client.get("/api/kb/wiki/search?q=权限节点").json()
    assert r["ok"] is True
    titles = [x["title"] for x in r["results"]]
    assert "LangGraph 权限节点" in titles
    assert "红烧肉做法" not in titles
    permission = next(hit for hit in r["results"] if hit["title"] == "LangGraph 权限节点")
    assert permission["excerpt"].startswith("权限节点按")
    # result shape
    first = r["results"][0]
    assert {"title", "path", "tags", "summary", "score", "matched_terms"} <= set(first)


def test_wiki_search_by_tag(client, kb_vault):
    r = client.get("/api/kb/wiki/search?tag=cooking").json()
    assert [x["title"] for x in r["results"]] == ["红烧肉做法"]


def test_wiki_list(client, kb_vault):
    r = client.get("/api/kb/wiki/list").json()
    assert r["ok"] is True
    titles = {p["title"] for p in r["pages"]}
    assert {"LangGraph 权限节点", "文件 Checkpointer", "红烧肉做法"} <= titles


def test_wiki_stats(client, kb_vault):
    r = client.get("/api/kb/wiki/stats").json()
    assert r["ok"] is True
    assert r["total_pages"] == 3
    assert "arch" in r["unique_tags"]
    assert r["total_links"] >= 1  # checkpointer links to permission


def test_wiki_index(client, kb_vault):
    r = client.post("/api/kb/wiki/index").json()
    assert r["ok"] is True
    assert r["indexed"] == 3
    assert "arch" in r["tags"]


def test_wiki_endpoints_guard_when_disabled(client):
    # no kb_vault -> knowledge disabled in default settings
    assert client.get("/api/kb/wiki/search?q=x").json()["ok"] is False
    assert client.get("/api/kb/wiki/list").json()["ok"] is False
    assert client.get("/api/kb/wiki/stats").json()["ok"] is False
    assert client.post("/api/kb/wiki/index").json()["ok"] is False


def test_wiki_put_config(client, isolated_home):
    vault = isolated_home / "does_not_exist_yet"
    r = client.put("/api/kb/wiki/config", json={"enabled": True, "vault_path": str(vault)}).json()
    assert r["ok"] is True
    assert r["config"]["enabled"] is True
    assert r["config"]["vault_path"] == str(vault)
    # usable now (enabled + path) but the empty vault indexes zero pages
    stats = client.get("/api/kb/wiki/stats").json()
    assert stats["ok"] is True
    assert stats["total_pages"] == 0


def test_archive_web_creates_one_compilable_raw_note(client, kb_vault, monkeypatch):
    from ginno_runtime.knowledge import citation_management
    from ginno_runtime.knowledge.frontmatter import split_frontmatter

    calls = []
    source = "https://example.com/guides/retention"
    raw_dir = kb_vault / "Ginno/Raw"
    raw_dir.mkdir()
    def fetch(url, *, max_chars):
        calls.append(url)
        return {
            "final_url": url,
            "title": "Retention guide",
            "text": "Keep records for 30 days.",
            "truncated": False,
        }

    monkeypatch.setattr(citation_management, "fetch_page", fetch)
    endpoint = "/api/kb/wiki/archive-web"
    saved = client.post(endpoint, json={"url": source + "#summary"}).json()
    assert saved["ok"] and not saved["reused"]
    assert saved["page"].startswith("Ginno/Raw/web/example.com/retention-")
    doc = kb_vault / saved["page"]
    metadata, body = split_frontmatter(doc.read_text(encoding="utf-8"))
    assert metadata["sources"] == [source]
    assert "Keep records for 30 days." in body
    doc.write_text(doc.read_text(encoding="utf-8") + "\nReviewed.", encoding="utf-8")
    reused = client.post(endpoint, json={"url": source}).json()
    assert reused["ok"] and reused["reused"] and reused["page"] == saved["page"]
    assert calls == [source] and doc.read_text().endswith("Reviewed.")
    assert saved["page"] not in [page["path"] for page in client.get("/api/kb/wiki/list").json()["pages"]]
    assert saved["page"] in [file["path"] for file in client.get("/api/kb/wiki/compile").json()["files"]]


def test_archive_web_keeps_public_fetch_and_vault_boundaries(client, kb_vault, tmp_path):
    endpoint = "/api/kb/wiki/archive-web"
    assert client.post(endpoint, json={"url": "http://127.0.0.1/"}).json()["code"] == "fetch_failed"
    raw = kb_vault / "Ginno/Raw"
    raw.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (raw / "web").symlink_to(outside, target_is_directory=True)
    assert client.post(endpoint, json={"url": "https://example.com/"}).json()["code"] == "invalid_archive_path"
    assert not list(outside.iterdir())
