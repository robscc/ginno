"""Resolve the exact worker distributed with Ginno's Monty client."""

from importlib.metadata import version
import os
from pathlib import Path
import subprocess
import sys
import sysconfig

MONTY_VERSION = "1.7.0"
ENGINE_TAG = f"monty-{MONTY_VERSION}/ginno-1"


def resolve_worker() -> Path:
    import pydantic_monty

    if pydantic_monty.__version__ != MONTY_VERSION:
        raise RuntimeError("Code Mode requires the pinned Monty client")
    name = "monty.exe" if sys.platform == "win32" else "monty"
    if getattr(sys, "frozen", False):
        worker = Path(sys._MEIPASS) / "code_mode_worker" / name
    else:
        if version("pydantic-monty-runtime") != MONTY_VERSION:
            raise RuntimeError("Code Mode requires the pinned Monty worker wheel")
        worker = Path(sysconfig.get_path("scripts")) / name
    if not worker.is_file() or not os.access(worker, os.X_OK):
        raise FileNotFoundError("The pinned Monty worker is unavailable")
    return worker.resolve()


if __name__ == "__main__":
    executable = resolve_worker()
    reported = subprocess.check_output([str(executable), "--version"], text=True, timeout=5)
    if reported.strip() != f"monty-runtime {MONTY_VERSION}":
        raise SystemExit(f"Unexpected Monty worker version: {reported.strip()}")
    print(executable)
