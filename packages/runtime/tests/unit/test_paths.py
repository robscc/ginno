"""Unit tests for path resolution, layout seeding, and settings migration."""

from __future__ import annotations

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths

pytestmark = pytest.mark.unit


def test_home_honors_ginno_home_env(isolated_home):
    # isolated_home sets $GINNO_HOME to the tmp path
    assert paths.home() == isolated_home.resolve()


def test_home_falls_back_to_dot_ginno(monkeypatch):
    monkeypatch.delenv("GINNO_HOME", raising=False)
    assert paths.home().name == ".ginno"


def test_ensure_layout_creates_tree_and_defaults(seeded_home):
    # Every directory a first-run user needs: later code (usage ledgers, mods
    # broker, teams, schedules…) writes into these assuming they exist.
    for sub in (
        "memory", "projects", "skills", "mcp", "hooks", "vectorstore", "logs",
        "cache", "agents", "workflows", "knowledge", "usage", "schedule-runs",
        "mods", "teams", "instincts",
    ):
        assert (seeded_home / sub).is_dir(), sub
    # The seed files are read back at startup — each must parse to the shape
    # its reader indexes into, not merely exist.
    settings = json.loads((seeded_home / "settings.json").read_text())
    assert settings["permissions"]["allow"] and settings["permissions"]["ask"]
    assert isinstance(settings["providers"], dict)
    assert json.loads((seeded_home / "config.json").read_text()) == {"theme": "dark"}
    assert (seeded_home / "MEMORY.md").read_text().strip()
    mcp = json.loads((seeded_home / "mcp" / "mcp.json").read_text())
    assert isinstance(mcp["mcpServers"], dict)


def test_ensure_layout_seeds_default_permissions(seeded_home):
    settings = json.loads((seeded_home / "settings.json").read_text())
    perms = settings["permissions"]
    assert "read_file" in perms["allow"]
    assert "Bash(rm -rf *)" in perms["deny"]
    assert "write_file" in perms["ask"]


def test_ensure_layout_seeds_default_agents(seeded_home):
    ids = {p.stem for p in (seeded_home / "agents").glob("*.json")}
    assert {"dev", "research", "writer"} <= ids


def test_settings_migration_anthropic(seeded_home):
    settings_file = seeded_home / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "model": {"provider": "anthropic", "name": "claude-x"},
                "env": {"ANTHROPIC_API_KEY": "sk-ant"},
            }
        )
    )
    paths.ensure_layout()
    migrated = json.loads(settings_file.read_text())
    assert migrated["providers"]["anthropic"]["enabled"] is True
    assert migrated["providers"]["anthropic"]["api_key"] == "sk-ant"
    assert migrated["providers"]["anthropic"]["default_model"] == "claude-x"
    assert migrated["default_provider"] == "anthropic"


def test_settings_migration_openai_compatible_becomes_custom(seeded_home):
    settings_file = seeded_home / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "model": {"provider": "openai", "name": "qwen"},
                "env": {"OPENAI_API_KEY": "sk-x", "OPENAI_BASE_URL": "https://example/v1"},
            }
        )
    )
    paths.ensure_layout()
    migrated = json.loads(settings_file.read_text())
    # an explicit base_url means an OpenAI-compatible endpoint -> custom card
    assert migrated["providers"]["custom"]["enabled"] is True
    assert migrated["providers"]["custom"]["base_url"] == "https://example/v1"
    assert migrated["default_provider"] == "custom"


def test_existing_providers_not_clobbered(seeded_home):
    settings_file = seeded_home / "settings.json"
    settings_file.write_text(
        json.dumps({"providers": {"custom": {"enabled": True, "api_key": "keep-me"}}})
    )
    paths.ensure_layout()
    after = json.loads(settings_file.read_text())
    assert after["providers"]["custom"]["api_key"] == "keep-me"


def test_session_dirs_layout(isolated_home):
    d = paths.session_files_dir("default", "sid123")
    assert d == paths.project_sessions_dir("default") / "sid123"
    assert paths.session_uploads_dir("default", "sid123") == d / "uploads"


def test_session_dir_coexists_with_checkpoint_file(isolated_home):
    # checkpoint is sessions/<sid>.json (file); session files are sessions/<sid>/ (dir)
    sess_dir = paths.project_sessions_dir("default")
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / "sid123.json").write_text("[]")  # checkpoint file
    fdir = paths.session_files_dir("default", "sid123")
    # Same parent, same base name, distinguished only by extension — the
    # accessor must target exactly that path (uploads live under it).
    assert fdir == sess_dir / "sid123"
    fdir.mkdir(parents=True, exist_ok=True)  # same base name, different type
    assert paths.session_uploads_dir("default", "sid123") == fdir / "uploads"
    assert (sess_dir / "sid123.json").is_file()
    assert (sess_dir / "sid123.json").read_text() == "[]"  # untouched by the dir
    assert fdir.is_dir()
    assert fdir.parent == sess_dir
    # a glob cleanup like `sessions/sid123*` would hit BOTH — the accessor targets
    # the exact .json instead, so deleting the checkpoint leaves the dir intact
    (sess_dir / "sid123.json").unlink()
    assert fdir.is_dir()


def test_default_settings_floating_key():
    """Floating quick-chat defaults (docs/floating-window-design.md §1.2)."""
    f = paths._DEFAULT_SETTINGS["floating"]
    # ⇧⌘Space — NOT ⌃⌥Space (collides with macOS input-source switching).
    # Must match DEFAULT_HOTKEY (lib.rs) and DEFAULT_FLOATING (pinPrefs.ts).
    assert f["hotkey"] == "CommandOrControl+Shift+Space"
    assert f["default_mode"] == "quick"
    assert f["fullscreen_policy"] == "avoid"
    assert f["pill_click_through"] is False
    assert 0 < f["inactive_opacity"] <= 1.0


def test_ensure_layout_seeds_floating_settings(seeded_home):
    data = json.loads((paths.home() / "settings.json").read_text())
    assert data["floating"]["visible_on_all_spaces"] is True
