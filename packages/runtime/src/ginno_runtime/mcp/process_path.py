"""Resolve the child PATH for user-configured global MCP processes."""

import os
import sys
from collections.abc import Mapping
from pathlib import Path


def stdio_path(overrides: Mapping[str, str] | None = None) -> str | None:
    if overrides is not None and "PATH" in overrides:
        return overrides["PATH"]
    inherited = os.environ.get("PATH")
    if sys.platform != "darwin":
        return inherited
    # Finder starts the app with a system-only PATH. Include the package
    # manager and user bin dirs for both the launcher and its interpreters.
    base = inherited if inherited is not None else os.defpath
    entries = base.split(os.pathsep)
    fallback = ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"))
    extra = [directory for directory in fallback if directory not in entries]
    return os.pathsep.join([base, *extra] if base else extra)
