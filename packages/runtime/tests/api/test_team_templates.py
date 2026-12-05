"""内置团队模板（api/team_templates.py）单测。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ginno_runtime.api import team_templates as tpl


def _agents(*ids: str):
    return [SimpleNamespace(id=i, name=i) for i in ids]


def test_registry_has_four_templates_with_unique_ids():
    ids = [t["id"] for t in tpl.TEAM_TEMPLATES]
    assert len(ids) == len(set(ids)) == 4
    assert "cabinet" in ids


def test_every_template_has_exactly_one_leader():
    for t in tpl.TEAM_TEMPLATES:
        roles = [m["role"] for m in t["members"]]
        assert roles.count("leader") == 1
        assert 1 < len(t["members"]) <= tpl._MAX_MEMBERS


def test_cabinet_leader_carries_report_contract():
    cab = next(t for t in tpl.TEAM_TEMPLATES if t["id"] == "cabinet")
    leader = next(m for m in cab["members"] if m["role"] == "leader")
    assert "未验证清单" in leader["instructions"]
    assert "已做、卡哪、需要什么" in leader["instructions"]


def test_resolve_picks_hinted_agents(monkeypatch):
    monkeypatch.setattr(tpl, "_resolve_agents", lambda: _agents("main", "explorer", "coder", "reviewer"))
    # 跳过 normalize 的注册表校验（它会把假 agent id 换成真实注册表的 id）
    monkeypatch.setattr(tpl.team_gen_api, "_normalize_spec", lambda s: s)
    out = tpl.resolve_template("cabinet")
    spec = out["spec"]
    by_name = {m["display_name"]: m for m in spec["members"]}
    assert by_name["首辅"]["agent_id"] == "main"
    assert by_name["翰林院编修"]["agent_id"] == "explorer"
    assert by_name["工部尚书"]["agent_id"] == "coder"
    assert by_name["大理寺卿"]["agent_id"] == "reviewer"
    # 归一化保证恰好一个 leader
    assert [m["role"] for m in spec["members"]].count("leader") == 1


def test_resolve_falls_back_round_robin_when_no_hints_hit(monkeypatch):
    monkeypatch.setattr(tpl, "_resolve_agents", lambda: _agents("only-agent"))
    monkeypatch.setattr(tpl.team_gen_api, "_normalize_spec", lambda s: s)
    out = tpl.resolve_template("research")
    # 单 agent 安装：全员落到同一 agent（多实例语义）
    assert all(m["agent_id"] == "only-agent" for m in out["spec"]["members"])


def test_resolve_round_robins_across_agents_when_no_hint_hits(monkeypatch):
    """无 hints 命中且有两个 agent：成员按序在两者间轮转（「多实例」的前提）。"""
    monkeypatch.setattr(tpl, "_resolve_agents", lambda: _agents("alpha", "beta"))
    monkeypatch.setattr(tpl.team_gen_api, "_normalize_spec", lambda s: s)
    # cabinet has 4 members > 2 agents: the 3rd/4th REUSE agents and must
    # keep alternating (a template with <= agents members can't tell).
    out = tpl.resolve_template("cabinet")
    tpl_members = next(t for t in tpl.TEAM_TEMPLATES if t["id"] == "cabinet")["members"]
    assert len(tpl_members) > 2, "precondition: more members than agents"
    got = [m["agent_id"] for m in out["spec"]["members"]]
    assert got == (["alpha", "beta"] * len(tpl_members))[: len(tpl_members)], got


def test_resolve_unknown_template_404():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        tpl.resolve_template("nope")
    assert ei.value.status_code == 404


def test_resolve_no_agents_400(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(tpl, "_resolve_agents", lambda: [])
    with pytest.raises(HTTPException) as ei:
        tpl.resolve_template("cabinet")
    assert ei.value.status_code == 400


def test_endpoints_shape(monkeypatch):
    import asyncio

    monkeypatch.setattr(tpl, "_resolve_agents", lambda: _agents("main", "reviewer"))
    listing = asyncio.run(tpl.list_templates())
    assert listing["ok"] is True
    # the listing IS the registry: every template, nothing invented
    assert sorted(t["id"] for t in listing["templates"]) == sorted(t["id"] for t in tpl.TEAM_TEMPLATES)
    preview = asyncio.run(tpl.preview_template("cabinet"))
    assert preview["ok"] is True
    members = preview["spec"]["members"]
    cabinet = next(t for t in tpl.TEAM_TEMPLATES if t["id"] == "cabinet")
    # the preview resolves the same roster: same size, same display names, exactly
    # one leader, and every member bound to SOME agent (ids are normalized to the
    # real registry, so they are not pinned here).
    assert len(members) == len(cabinet["members"])
    assert [m["display_name"] for m in members] == [m["display_name"] for m in cabinet["members"]]
    assert [m["role"] for m in members] == [m["role"] for m in cabinet["members"]]
    assert [m["role"] for m in members].count("leader") == 1
    assert all(isinstance(m["agent_id"], str) and m["agent_id"] for m in members), members
