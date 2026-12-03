"""Read-side wiki maintenance: INDEX regeneration + broken-link lint.

Moved out of the deleted deterministic compiler (agent-wiki-workflow-design.md
§4): wiki pages are now written by the agent workflow, but these two helpers
only *read* pages, so they work no matter who authored them. They back the
``kb_wiki_index`` / ``kb_wiki_lint`` workflow entries and the KB page.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import frontmatter as fm
from .indexer import WikiIndexer

_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")


def _wiki_indexer(vault_path: str | Path, wiki_dir: str) -> WikiIndexer:
    # Association/INDEX/lint stay scoped to the compiled wiki dir — they must
    # never touch the user's raw docs (knowledge-and-wiki-design.md §4.5 note).
    return WikiIndexer(Path(vault_path), include_dirs=[wiki_dir])


def update_index(vault_path: str | Path, wiki_dir: str = "Ginno/Wiki") -> dict:
    """Publish a generated directory while preserving user-owned index files."""
    from ..atomic_json import write_text
    from ..tools.builtin import _path_rw_lock
    from .documents import create_page

    vault = Path(vault_path).expanduser().resolve()
    wdir = vault / wiki_dir
    marker = "<!-- ginno-generated-index -->"
    names = ("INDEX.md", "GINNO-INDEX.md")
    idx = _wiki_indexer(vault, wiki_dir)
    idx.scan()
    groups: dict[str, list] = {}
    for entry in idx.get_entries():
        path = Path(entry.relative_path)
        if path.parent == Path(wiki_dir) and path.name in names:
            continue
        groups.setdefault(path.parent.as_posix(), []).append(entry)
    pages = sum(len(entries) for entries in groups.values())
    out = ["---", 'title: "Wiki Index"', "permission: public", "---", "", marker,
           "# Wiki Index", "", f"_Auto-generated. {pages} pages._", ""]
    for grp in sorted(groups):
        out.extend((f"## {grp}", ""))
        for entry in sorted(groups[grp], key=lambda page: page.title.casefold()):
            out.append(f"- [[{entry.relative_path}|{entry.title}]]")
        out.append("")
    for name in names:
        target = wdir / name
        with _path_rw_lock(target).write_guard():
            if target.is_symlink():
                continue
            try:
                if not target.exists():
                    create_page(target, "\n".join(out))
                elif marker in target.read_text(encoding="utf-8", errors="replace").splitlines()[:12]:
                    write_text(target, "\n".join(out), preserve_mode=True)
                else:
                    continue
            except FileExistsError:
                continue
            except OSError:
                return {"status": "failed", "pages": pages}
            return {"status": "written", "path": target.relative_to(vault).as_posix(), "pages": pages}
    return {"status": "preserved", "pages": pages}


def lint_links(vault_path: str | Path, wiki_dir: str = "Ginno/Wiki") -> list[dict]:
    """Broken ``[[wikilinks]]`` across wiki pages, ``[{page, link}, ...]``.

    A Key Concepts link whose target page never materialized is exactly how
    "链接都没有详细内容" happens silently (2026-10-06 incident) — report
    instead. Targets match an indexed page title, vault-relative path, or stem.
    """
    vault = Path(vault_path).expanduser().resolve()
    idx = _wiki_indexer(vault, wiki_dir)
    idx.scan()
    entries = idx.get_entries()
    titles = {e.title for e in entries}
    paths: set[str] = set()
    for e in entries:
        p = Path(e.relative_path).as_posix()
        paths.add(p)
        paths.add(Path(p).stem)
    broken: list[dict] = []
    for e in entries:
        try:
            text = Path(e.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        body = fm.split_frontmatter(text)[1]
        for m in _LINK_RE.finditer(body):
            target = m.group(1).strip()
            if target in titles or target in paths:
                continue
            broken.append({"page": e.title, "link": target})
    return broken
