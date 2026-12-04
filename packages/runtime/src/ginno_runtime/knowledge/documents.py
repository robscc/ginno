"""Common Markdown I/O for knowledge pages, compilation, and saved drafts."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from ..atomic_json import write_text
from . import frontmatter as fm


def vault_id(vault: Path | str) -> str:
    return sha256(str(Path(vault).expanduser().resolve()).encode()).hexdigest()


def within(root: Path, path: str | Path) -> Path | None:
    """Resolve a path within the vault. A link out of the vault is out of scope."""
    target = (root / path).resolve()
    return target if target.is_relative_to(root) else None


def read_page(root: Path, path: Path) -> dict:
    data = path.read_bytes()
    raw = data.decode("utf-8", errors="replace")
    meta, body = fm.split_frontmatter(raw)
    return {
        "ok": True,
        "exists": True,
        "path": path.relative_to(root).as_posix(),
        "vault_id": vault_id(root),
        "version": sha256(data).hexdigest(),
        "title": str(meta.get("title") or "").strip() or fm.extract_title(body) or path.stem,
        "tags": fm._as_list(meta.get("tags")),
        "links": fm.extract_wikilinks(body),
        "raw": raw,
        **({"source_url": str(meta["source_url"])} if meta.get("source_url") else {}),
        **({"source_session": str(meta["source_session"])} if meta.get("source_session") else {}),
    }


def create_page(path: Path, raw: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, raw, replace=False)
