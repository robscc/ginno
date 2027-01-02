"""Semantic fuse for destructive rm commands (home / disk / system roots)."""
from __future__ import annotations

import pytest

from ginno_runtime.tools.danger_guard import check_command

pytestmark = pytest.mark.unit

HOME = "/Users/alice"
CWD = "/Users/alice/workspace/project"


@pytest.mark.parametrize("command", [
    "rm -rf ~",
    "rm -rf ~/",
    "rm -rf $HOME",
    "rm -rf ${HOME}",
    "rm -rf /Users/alice",
    "rm -rf /",
    "rm -rf /*",
    "rm -rf /Users",
    "rm -rf /Users/*",
    "rm -rf /System",
    "rm -rf /Library",
    "rm -rf /Applications",
    "rm -rf /usr",
    "rm -rf /etc",
    "rm -rf /var",
    "rm -rf /Volumes",
    "rm -rf /Volumes/Macintosh\\ HD",
    "rm -rf --no-preserve-root /",
    "rm -r ~",
    "rm -f ~",
    "sudo rm -rf /",
    "rm -rf .",
    "rm -rf ..",
    "sh -c 'rm -rf ~'",
    "bash -c \"rm -rf /System\"",
])
def test_refuses_protected_roots(command):
    assert check_command(command, cwd=HOME, home=HOME) is not None


def test_refuses_script_file(tmp_path):
    script = tmp_path / "clean.sh"
    script.write_text("#!/bin/sh\nrm -rf ~\n", encoding="utf-8")
    assert check_command(f"bash {script}", cwd=HOME, home=HOME) is not None


def test_refuses_here_doc_body():
    command = "cat <<'EOF' > clean.sh\nrm -rf $HOME\nEOF\nsh clean.sh\n"
    assert check_command(command, cwd=CWD, home=HOME) is not None


@pytest.mark.parametrize("command", [
    "rm -rf node_modules",
    "rm -rf /tmp/ginno-test",
    "rm -rf ~/workspace/project/dist",
    "rm -rf ./build",
    "rm -rf /Users/alice/workspace/project/node_modules",
    "rm -f /tmp/x",
    "echo rm -rf ~",
    "ls -la",
])
def test_allows_ordinary_deletions(command):
    assert check_command(command, cwd=CWD, home=HOME) is None
