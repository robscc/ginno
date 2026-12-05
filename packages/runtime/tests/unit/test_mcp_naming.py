"""MCP 工具名 ASCII 化（mcp/naming.py）。

2026-10-23：中文服务器名（「钉钉文档」）直接拼进 ``mcp_{server}_{tool}``，
OpenAI 兼容端点以 ``Invalid 'tools[N].function.name'`` 400 拒绝整个 turn。
命名是权限 pattern / disabled_tools / 图指纹的共同契约，这里把规则钉死。
"""

from __future__ import annotations

import re

from ginno_runtime.mcp import naming

VALID = re.compile(r"^[a-zA-Z0-9_-]+$")


def test_ascii_names_unchanged() -> None:
    # 存量 ASCII 配置零迁移。
    assert naming.server_slug("vault") == "vault"
    assert naming.server_prefix("vault") == "mcp_vault_"
    assert naming.full_tool_name("vault", "read_file") == "mcp_vault_read_file"


def test_chinese_server_name_is_valid_stable_and_distinct() -> None:
    a = naming.full_tool_name("钉钉文档", "search_documents")
    assert VALID.match(a), a
    assert a == naming.full_tool_name("钉钉文档", "search_documents")  # 稳定
    assert a.startswith(naming.server_prefix("钉钉文档"))
    # 不同原名不能压成同一个 slug（都含中文时尤其容易）。
    b = naming.full_tool_name("钉钉待办", "search_documents")
    assert VALID.match(b), b
    assert a != b


def test_tool_name_with_invalid_chars_is_sanitized() -> None:
    full = naming.full_tool_name("vault", "files.search")
    assert VALID.match(full), full
    tail = full[len(naming.server_prefix("vault")):]
    assert tail == naming.tool_slug("files.search")
    cn = naming.full_tool_name("vault", "搜索")
    assert VALID.match(cn), cn


def test_long_names_are_capped_at_provider_limit() -> None:
    # provider 函数名上限 64；截断后用原名哈希防碰撞。
    a = naming.full_tool_name("server", "x" * 200)
    assert len(a) <= 64, a
    assert VALID.match(a)
    assert a == naming.full_tool_name("server", "x" * 200)  # 稳定
    b = naming.full_tool_name("server", "x" * 199 + "y")
    assert len(b) <= 64 and a != b  # 只差末字符也不能撞车


def test_empty_names_degrade_safely() -> None:
    # 空服务器名/工具名退化为占位 srv（不产出空段、不产出 "mcp__"）
    assert naming.full_tool_name("", "") == "mcp_srv_srv"
    assert naming.server_prefix("") == "mcp_srv_"
    assert naming.full_tool_name("vault", "") == "mcp_vault_srv"


def test_every_server_name_in_a_config_yields_a_valid_prefix(tmp_path) -> None:
    """配置文件里的每个服务器名（含中文名）都要产出合法前缀。

    样本是固定的临时文件，不读真实用户配置：原用例读 ~/.ginno/mcp/mcp.json，
    读不到就直接 return 当通过，结果取决于跑测试的机器，CI 上恒为空跑。
    """
    from ginno_runtime import jsonx as json

    names = ["vault", "my-server.v2", "Trello", "钉钉文档", "知识 库", "a" * 80]
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {n: {"command": "x"} for n in names}}), encoding="utf-8")

    data = json.load(open(config))
    servers = data.get("mcpServers") or data.get("servers") or {}
    assert sorted(servers) == sorted(names), "夹具必须覆盖全部样本名，否则下面的循环会空跑"
    for name in servers:
        assert VALID.match(naming.server_prefix(name)), name