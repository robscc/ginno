"""Skill install/uninstall core — shared by the REST API and agent tools.

Extracted from the old ``POST /api/skills/import-dir`` handler (2026-08) so
the agent-side ``install_skills`` tool and the UI endpoint share ONE
implementation. Semantics are unchanged:

* Each sub-directory containing a ``SKILL.md`` (case-insensitive) is one
  skill; the whole sub-directory (scripts, reference docs, ...) is copied so
  script-backed skills keep working. A path that is itself a single skill
  directory imports just that one.
* Existing skills are skipped unless ``overwrite`` is true.
* The loader expects ``SKILL.md`` (case-sensitive glob), so a lowercase
  ``skill.md`` is force-renamed on case-insensitive filesystems.
"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path

from .. import paths
from . import cache as skill_cache
from . import integrity
from .loader import _parse_skill_file


def find_skill_md(d: Path) -> Path | None:
    """The SKILL.md (any case) directly inside ``d``, if any."""
    try:
        for f in d.iterdir():
            if f.is_file() and f.name.lower() == "skill.md":
                return f
    except OSError:
        return None
    return None


def sanitize_name(n: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", (n or "").strip()).strip("-") or "skill"


def import_skills_from_dir(
    raw: str,
    overwrite: bool = False,
    dest_root: Path | None = None,
) -> dict:
    """Import skill(s) from a local directory into ``dest_root`` (default:
    the global skills dir). Returns the report shape the REST endpoint has
    always returned: ``{ok, scanned, imported, skipped, errors}`` (or
    ``{ok: False, error}`` for a bad path)."""
    if not raw:
        return {"ok": False, "error": "path required"}
    src = Path(raw).expanduser().resolve()
    if not src.is_dir():
        return {"ok": False, "error": f"not a directory: {raw}"}

    candidates = [src] if find_skill_md(src) else sorted(
        c for c in src.iterdir()
        if c.is_dir() and not c.name.startswith(".") and not integrity.is_ignored_skill_dir(c.name)
        and find_skill_md(c)
    )

    imported: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    dest_root = dest_root or paths.global_skills_dir()
    dest_root.mkdir(parents=True, exist_ok=True)

    for c in candidates:
        smd = find_skill_md(c)
        if not smd:
            continue
        parsed = _parse_skill_file(smd)
        name = sanitize_name(parsed.name if parsed and parsed.name else c.name)
        target = dest_root / name
        if target.exists() and not overwrite:
            skipped.append({"name": name, "reason": "exists"})
            continue
        try:
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(c, target, ignore=integrity.copy_exclusions)
            # Ginno's loader expects SKILL.md (its glob is case-sensitive), but the
            # source may use lowercase skill.md. On case-insensitive filesystems
            # (macOS APFS) a direct rename is a no-op, so go via a temp name to
            # force the case change; detect the real on-disk name via iterdir.
            actual = next(
                (f for f in target.iterdir() if f.is_file() and f.name.lower() == "skill.md"),
                None,
            )
            if actual is not None and actual.name != "SKILL.md":
                tmp = target / f".skill_md_rename_{uuid.uuid4().hex}"
                actual.rename(tmp)
                tmp.rename(target / "SKILL.md")
            body = (parsed.body if parsed else "") or ""
            scan = integrity.scan_directory(target, body)
            scripts = integrity.detect_install_scripts(target, body)
            source = integrity.classify_source(c)
            tier = integrity.scope_for_dir(dest_root)
            needs_confirm = integrity.requires_confirmation(scan, scripts)
            if tier is not None:
                integrity.record_install(
                    target,
                    scope=tier[0],
                    source_id=tier[1],
                    name=name,
                    source=source,
                    scan=scan,
                    install_scripts=scripts,
                    confirmation="pending" if needs_confirm else "confirmed",
                    approved_scripts=[],
                )
            imported.append({
                "name": name,
                "description": (parsed.description if parsed else "") or "",
                "from": str(c),
                "scope": tier[0] if tier else "",
                "source": source,
                "scan": scan,
                "install_scripts": scripts,
                "approved_scripts": [],
                "requires_confirmation": needs_confirm,
                "integrity": {"status": ("pending" if needs_confirm else "ok")
                              if tier else "external"},
            })
        except Exception as e:  # noqa: BLE001
            errors.append({"name": c.name, "error": f"{type(e).__name__}: {e}"})

    if imported:
        skill_cache.invalidate()  # new/overwritten skill files: drop validated catalogs now
    return {
        "ok": True,
        "scanned": len(candidates),
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
    }


def uninstall_skill(
    name: str,
    project_slug: str | None = None,
    repo_dir: str | None = None,
    scope: str = "auto",
) -> dict:
    """Remove an installed skill by name.

    ``scope="auto"`` (default) removes the project-scoped copy first (it is
    the effective one), then the global copy. An explicit scope removes only
    that tier. ``repo_dir`` is a repo root whose ``.claude/skills/<name>`` is
    the ``"repo"`` tier — that tree belongs to another agent, so it is only
    ever touched when asked for by name. ``{ok, removed: [scope]}``.

    Built-in skills (shipped with the runtime) are never removable — if the
    only copy on disk is a built-in, report it as not found."""
    repo = Path(repo_dir) / ".claude" / "skills" / name if repo_dir else None
    proj = (
        paths.project_skills_dir(project_slug) / name
        if project_slug and scope in ("auto", "project")
        else None
    )
    glob = paths.global_skills_dir() / name if scope in ("auto", "global") else None
    removed: list[str] = []
    if scope in ("auto", "repo") and repo is not None and repo.is_dir():
        shutil.rmtree(repo)
        removed.append("repo")
    if proj is not None and proj.is_dir():
        shutil.rmtree(proj)
        removed.append("project")
        if project_slug:
            integrity.forget("project", project_slug, name)
    if glob is not None and glob.is_dir():
        shutil.rmtree(glob)
        removed.append("global")
        integrity.forget("global", "local", name)
    if not removed:
        from .loader import SkillLoader

        s = SkillLoader(project_slug=project_slug).get(name)
        if s and s.builtin:
            return {"ok": False, "error": f"builtin skill cannot be uninstalled: {name}"}
        return {"ok": False, "error": f"skill not found: {name}"}
    skill_cache.invalidate()
    return {"ok": True, "removed": removed}


def _agent_package(source: Path, root: Path, overwrite: bool, fence) -> tuple[str, dict]:
    """Stage outside the loader's glob. Never delete an old tree before validation."""
    from tempfile import TemporaryDirectory

    from .exclusive import _parse_frontmatter, _skill_dir

    def check_entries(directory, names):
        ignored = integrity.copy_exclusions(directory, names)
        for name in names:
            entry = Path(directory) / name
            if entry.is_symlink() or fence.denied(entry):
                raise ValueError(f"linked or protected entry: {name}")
            if not entry.is_dir() and (not entry.is_file() or entry.stat().st_nlink != 1):
                raise ValueError(f"not a regular standalone file: {name}")
        return ignored

    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("source and destination overlap")
    with TemporaryDirectory(dir=root.parent) as temp:
        stage = Path(temp) / "new"
        shutil.copytree(source, stage, symlinks=True, ignore=check_entries)
        docs = [p for p in stage.iterdir() if p.name.lower() == "skill.md"]
        if len(docs) != 1 or not docs[0].is_file() or docs[0].is_symlink():
            raise ValueError("expected exactly one regular SKILL.md")
        doc = docs[0]
        if doc.name != "SKILL.md":
            doc = doc.rename(Path(temp) / "doc").rename(stage / "SKILL.md")
        meta = _parse_frontmatter(doc.read_bytes().decode("utf-8")) or {}
        name = meta.get("name")
        description = meta.get("description")
        if not isinstance(name, str) or name != name.strip():
            raise ValueError("SKILL.md requires a valid name")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("SKILL.md requires a name and description")
        target = _skill_dir(root.parent.name, name)
        parsed = _parse_skill_file(doc)
        if not parsed or not parsed.body or not (parsed.model_invocable() or parsed.user_invocable()):
            raise ValueError("missing skill body or invalid trigger")
        if not isinstance(parsed.allowed_tools, list) or any(not isinstance(t, str) for t in parsed.allowed_tools):
            raise ValueError("tools must be a list of strings")
        scan = integrity.scan_directory(stage, parsed.body)
        scripts = integrity.detect_install_scripts(stage, parsed.body)
        origin = integrity.classify_source(source)
        pending = integrity.requires_confirmation(scan, scripts)
        root.mkdir(exist_ok=True)
        # Keep the backup outside temporary cleanup if the filesystem also fails rollback.
        old = root.parent / f".skill-backup-{uuid.uuid4().hex}"
        if target.exists():
            if not overwrite:
                return "skipped", {"name": name, "reason": "exists"}
            if not target.is_dir():
                raise ValueError("destination is not a directory")
            target.rename(old)
        try:
            stage.rename(target)
            try:
                integrity.record_install(
                    target, scope="agent", source_id=root.parent.name, name=name,
                    source=origin, scan=scan, install_scripts=scripts,
                    confirmation="pending" if pending else "confirmed", approved_scripts=[],
                )
            except Exception:
                target.rename(stage)
                raise
        except Exception:
            if old.exists():
                old.rename(target)
            raise
        if old.exists():
            shutil.rmtree(old)
        return "imported", {
            "name": name, "description": description, "from": str(source), "scope": "agent",
            "source": origin, "scan": scan, "install_scripts": scripts,
            "requires_confirmation": pending, "approved_scripts": [],
        }


def import_agent_skills(
    raw: str, agent_id: str, overwrite: bool = False, *, access_roots: tuple[str, ...] = (),
) -> dict:
    """Import private trees without changing the role's policy or permissions."""
    from ..agents import registry
    from ..tools.path_policy import _DenyPolicy
    from .policy import agent_skills_dir

    root = agent_skills_dir(agent_id) if isinstance(agent_id, str) else None
    if root is None or agent_id.strip() != agent_id:
        return {"ok": False, "error": "target=agent requires a valid agent_id"}
    if not isinstance(overwrite, bool):
        return {"ok": False, "error": "overwrite must be a boolean"}
    if not isinstance(raw, str) or not raw.strip():
        return {"ok": False, "error": "path required"}
    try:
        registry.validate_agent_id(agent_id)
        with registry._UPDATE_LOCK:
            if any(p.is_symlink() for p in (paths.agents_dir(), root.parent, root, registry._agent_path(agent_id))):
                raise ValueError("agent paths must not be links")
            agent = registry.get_agent(agent_id)
            if agent is None or agent.id != agent_id:
                return {"ok": False, "error": "unknown agent"}
            if agent.archived_at:
                return {"ok": False, "code": "AGENT_ARCHIVED", "error": "agent is archived"}
            src = Path(raw).expanduser()
            if not src.is_absolute() or any(p.is_symlink() for p in (src, *src.parents)):
                raise ValueError("absolute source directory without links required")
            src = src.resolve(strict=True)
            mounts = [Path(p).resolve() for p in access_roots]
            fence = _DenyPolicy(None, mounts)
            if mounts and not any(src.is_relative_to(p) for p in mounts):
                raise ValueError("source outside session directories")
            if fence.denied(src) or src.is_relative_to(paths.agents_dir()) or not src.is_dir() or src == src.parent:
                raise ValueError("protected or invalid source directory")
            entries = list(src.iterdir())
            if any(p.is_symlink() for p in entries):
                raise ValueError("source contains a link")
            candidates = [src] if find_skill_md(src) else sorted(
                p for p in entries if not p.name.startswith(".") and p.is_dir() and not fence.denied(p)
                and not integrity.is_ignored_skill_dir(p.name)
                and any(f.name.lower() == "skill.md" for f in p.iterdir())
            )
            if not candidates:
                raise ValueError("no SKILL.md found")
            root.parent.mkdir(parents=True, exist_ok=True)
            result = {"ok": True, "scanned": len(candidates), "imported": [], "skipped": [], "errors": []}
            for source in candidates:
                try:
                    key, item = _agent_package(source, root, overwrite, fence)
                    result[key].append(item)
                except Exception as exc:  # noqa: BLE001 — isolate malformed packages in a collection
                    result["errors"].append({"name": source.name, "error": str(exc)})
            if result["errors"] and not result["imported"]:
                result.update(ok=False, error=result["errors"][0]["error"])
            if result["imported"]:
                skill_cache.invalidate()
            return result
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
