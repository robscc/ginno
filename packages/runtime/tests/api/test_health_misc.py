"""API integration tests for health, settings, and misc endpoints."""

from __future__ import annotations

import pytest

from ginno_runtime import server

pytestmark = pytest.mark.api


def test_health(client):
    from ginno_runtime._version import __version__

    r = client.get("/api/health").json()
    assert r["ok"] is True
    # 断言单一真源而非字面量：历史上这里硬编码 "0.1.0"，
    # 发版 bump 到 0.3.3 后本测试反而成了漂移的帮凶（2026-11-15）。
    assert r["version"] == __version__


def test_settings_get_seeded(client):
    settings = client.get("/api/settings").json()
    assert "providers" in settings
    assert "permissions" in settings


def test_settings_put_roundtrip(client):
    payload = {"providers": {}, "custom_key": "value"}
    assert client.put("/api/settings", json=payload).json()["ok"] is True
    assert client.get("/api/settings").json()["custom_key"] == "value"


def test_unknown_api_route_is_a_json_404_whether_or_not_the_ui_is_bundled(client, monkeypatch):
    """NEW-01（harness run-20261118）：未知的 /api/* 必须落 API 错误契约
    （404 + JSON），绝不被 SPA 兜底吞成 200+HTML——前端拿到 HTML 当 JSON 解析，
    真正的 404 被掩盖。这条契约与前端是否打包无关，所以两种产物状态都断言。

    旧用例在「已打包」分支断言 200+text/html，与该修复相悖：CI 没有前端产物
    走的是另一分支所以一直绿，只有带 web/out 的开发机才暴露。"""
    body = {"ok": False, "error": "unknown API endpoint: /api/this/route/does/not/exist"}
    r = client.get("/api/this/route/does/not/exist")
    assert r.status_code == 404 and r.json() == body
    monkeypatch.setattr(server, "WEB_OUT", None)  # 未打包
    r2 = client.get("/api/this/route/does/not/exist")
    assert r2.status_code == 404 and r2.json() == body


def test_unknown_page_route_serves_the_spa_only_when_bundled(client, monkeypatch, tmp_path):
    """非 API 的深链（如 /kb/...）：已打包 → 回 index.html（200 text/html）；
    未打包 → 404。保证未知路径不会 500，也不与真实接口冲突。"""
    bundled = tmp_path / "out"
    bundled.mkdir()
    (bundled / "index.html").write_text("<html>spa-shell</html>", encoding="utf-8")
    monkeypatch.setattr(server, "WEB_OUT", bundled)
    r = client.get("/kb/deep/link")
    assert r.status_code == 200, r.text
    assert r.headers.get("content-type", "").startswith("text/html")
    assert "spa-shell" in r.text
    monkeypatch.setattr(server, "WEB_OUT", None)
    assert client.get("/kb/deep/link").status_code == 404


def test_skills_body_unknown_returns_empty(client):
    r = client.get("/api/skills/nope/body").json()
    assert r["ok"] is False
    assert r["body"] == ""
