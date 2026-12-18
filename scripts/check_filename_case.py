#!/usr/bin/env python3
"""Filename case guard.

Module specifiers carry no extension, so on a case-insensitive disk (the macOS
default) `./DelegatedInbox` can reach both `DelegatedInbox.tsx` and
`delegatedInbox.ts`. TypeScript then fails with TS1149 / "has no exported member"
and `next build` stops, while CI (Linux) and case-sensitive volumes stay green.
The same applies to `utils.ts` next to a `Utils/` directory.

Fails when two entries in one directory share a stem or name that differs only by
case. Name-based, so it reports the same on every filesystem.

Exit code 1 on any collision.
"""

from __future__ import annotations

import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def listed() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    return sorted({p.decode("utf-8") for p in out.split(b"\0") if p})


def main() -> int:
    if not (ROOT / ".git").exists() and not (ROOT / ".git").is_file():
        print(f"check_filename_case: {ROOT} is not a git checkout", file=sys.stderr)
        return 2
    files: dict[str, set[str]] = defaultdict(set)
    dirs: dict[str, set[str]] = defaultdict(set)
    for rel in listed():
        path = ROOT / rel
        if not path.exists():
            continue  # removed in the working tree, still in the index
        parent, name = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        if path.is_dir():
            dirs[parent].add(name)
        else:
            files[parent].add(name)
    problems: list[str] = []
    for parent, names in sorted(files.items()):
        stems: dict[str, set[str]] = defaultdict(set)
        for name in names:
            stems[Path(name).stem.lower()].add(Path(name).stem)
        for low, exact in sorted(stems.items()):
            if len(exact) > 1:
                clash = sorted(n for n in names if Path(n).stem.lower() == low)
                problems.append(f"{parent or '.'}: {clash} differ only by case")
        for name in sorted(names):
            stem = Path(name).stem
            for other in dirs[parent]:
                if other.lower() == stem.lower() and other != stem:
                    problems.append(f"{parent or '.'}: file '{name}' and directory '{other}' differ only by case")
    for line in problems:
        print("ERROR", line)
    print(f"check_filename_case: {len(problems)} case collision(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
