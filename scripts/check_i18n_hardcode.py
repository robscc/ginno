#!/usr/bin/env python3
"""Hardcoded UI copy guard (companion to check_i18n.py).

check_i18n.py proves the en/zh-CN catalogs agree with each other; it cannot see copy
that never reached the catalog. This script scans apps/web/src for the two ways that
happens and fails with file:line details:

  A. locale branching written by hand — `zh ? "…" : "…"`, `startsWith("zh")` outside i18n/
  B. user-facing Chinese written as a code literal (string / template / JSX text)

Both must go through the catalogs: `useTranslations` in components, the `uiText()`
reader in plain modules. Matching runtime-emitted text (error/status/prefix parsers) is
not UI copy; such files are listed in ALLOWED with the reason. Add a file there only
when its Chinese is matched against, not shown.

English-only literals (rule C) are only reported: telling UI copy from identifiers,
shortcuts and protocol names needs a human, but the list should stay short and known.

Exit code 1 when rule A or B has a hit.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

WEB_SRC = Path(__file__).resolve().parent.parent / "apps" / "web" / "src"
SKIP_SUFFIXES = (".test.ts", ".test.tsx", ".d.ts")
# path relative to apps/web/src → why its Chinese literals are legitimate
ALLOWED = {
    "i18n": "locale readers and the legacy bilingual t(en, zh) helper",
    "lib/toolLabels.ts": "maps status text emitted by the runtime",
    "lib/mermaidSalvage.ts": "regex character classes and diagram repair comments",
    "components/chat/FileViewer.tsx": "matches runtime preview error text",
    "components/chat/blocks.tsx": "strips the request/progress prefix emitted by the runtime",
    "components/chat/mcpApps/pageReference.ts": "parses persisted pre-XML MCP page reference prefixes",
    "components/chat/blocks/subagentParse.ts": "parses markers emitted by the runtime",
    "components/chat/streamCore.ts": "language-specific matching keywords for agent suggestions",
    "components/chat/stream/AgentChips.tsx": "passes the locale into streamCore keyword matching",
    # TODO(i18n): #604 landed these files after this guard was written; their copy is
    # still written by hand. Move it into the catalogs and drop these entries.
    "components/team/TeamMemoryReviewModal.tsx": "#604: pending catalog migration",
    "components/settings/AgentMemoryPanel.tsx": "#604: pending catalog migration",
    "lib/api/agentMemory.ts": "#604: pending catalog migration",
    "components/settings/agents/AgentHome.tsx": "#604: pending catalog migration",
    "components/settings/agents/AgentDialogs.tsx": "#604: pending catalog migration",
    "components/settings/ModelConfigForm.tsx": "inline zh-CN/en label map for tag controls",
    "app/connectors/page.tsx": "prefill prompts through the bilingual t(en, zh) helper",
}
CJK = re.compile(r"[\u4e00-\u9fff]")
RULE_A = re.compile(r"""\bzh\s*\?\s*["'`]|startsWith\(\s*["']zh["']\s*\)|===\s*["']zh(-CN)?["']""")
RULE_C = {
    "jsx-text": re.compile(r"""\{\s*"([A-Z][a-z]+(?: [a-zA-Z]+)+)"\s*\}"""),
    "attribute": re.compile(
        r"""\b(?:title|placeholder|aria-label|label|description|message|confirmLabel|cancelLabel|alt|subtitle|tooltip|helperText)="""
        r""""([A-Z][a-z]+(?: [a-zA-Z]+)+)\""""
    ),
    "ternary": re.compile(r"""\?\s*"([A-Z][a-z]+(?: [a-zA-Z]+)+)"\s*:\s*["'`]"""),
}


def strip_comments(lines: list[str]) -> list[tuple[int, str]]:
    """Line numbers → code with //, /* */ and {/* */} comments removed."""
    out: list[tuple[int, str]] = []
    in_block = False
    for number, raw in enumerate(lines, 1):
        line = raw
        if in_block:
            end = line.find("*/")
            if end == -1:
                continue
            line, in_block = line[end + 2 :], False
        while True:
            start = line.find("/*")
            if start == -1:
                break
            end = line.find("*/", start + 2)
            if end == -1:
                line, in_block = line[:start], True
                break
            line = line[:start] + line[end + 2 :]
        # a // outside any quoted span (count the quotes before it; an odd count means inside)
        for match in re.finditer(r"//", line):
            before = line[: match.start()]
            if before.count('"') % 2 == 0 and before.count("'") % 2 == 0 and before.count("`") % 2 == 0:
                line = before
                break
        out.append((number, line))
    return out


def allowed_reason(rel: str) -> str | None:
    for key, reason in ALLOWED.items():
        if rel == key or rel.startswith(key + "/"):
            return reason
    return None


def scan(report_english: bool) -> int:
    errors: list[str] = []
    english: list[str] = []
    for path in sorted(WEB_SRC.rglob("*")):
        if path.suffix not in (".ts", ".tsx") or path.name.endswith(SKIP_SUFFIXES):
            continue
        rel = path.relative_to(WEB_SRC).as_posix()
        reason = allowed_reason(rel)
        for number, code in strip_comments(path.read_text(encoding="utf-8").splitlines()):
            if not code.strip():
                continue
            if RULE_A.search(code) and reason is None:
                errors.append(f"{rel}:{number}: A locale branch written by hand: {code.strip()[:90]}")
            if CJK.search(code) and re.search(r"""["'`]|>\s*\S""", code) and not reason:
                errors.append(f"{rel}:{number}: B Chinese UI copy outside the catalog: {code.strip()[:90]}")
            if report_english and path.suffix == ".tsx" and not RULE_A.search(code):
                for name, pattern in RULE_C.items():
                    for match in pattern.finditer(code):
                        text = match.group(1)
                        if re.search(r"[{}<>=$]|\b[A-Z]{2,}\b", text):
                            continue
                        english.append(f"{rel}:{number}: {name}: {text}")
    for line in errors:
        print("ERROR", line)
    for line in english:
        print("english", line)
    print(f"check_i18n_hardcode: {len(errors)} error(s), {len(english)} english-only literal(s) reported")
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--english", action="store_true", help="also list English-only UI literals")
    args = parser.parse_args()
    if not WEB_SRC.is_dir():
        print(f"check_i18n_hardcode: missing {WEB_SRC}", file=sys.stderr)
        return 2
    return scan(args.english)


if __name__ == "__main__":
    sys.exit(main())
