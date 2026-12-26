"""专属技能（agent-product-review v1.3 §5 / P05-05）。

专属技能只属于当前角色：``~/.ginno/agents/<id>/skills/<name>/SKILL.md``，
不参加其他角色的公共扫描（加载器只在 scope.agent_id 等于目录归属时枚举）。

- 新建 / 编辑 / 删除：只能由设置页的用户操作触发（模型没有对应工具，禁止
  模型自行改授权）。
- 发布到公共库：两步——先 :func:`preview_publish`（敏感内容扫描、重名冲突、
  受影响角色），再 :func:`publish`（必须显式 ``confirm``；重名默认不覆盖，
  ``overwrite`` 才替换）。发布后专属原件保持独立（复制，不是移动）。

路径纪律：``name`` 必须匹配 ``_NAME_RE``；目录必须是真实目录且位于专属根下
（拒绝符号链接跳出根）。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .. import paths
from . import cache as skill_cache
from . import integrity
from .loader import Skill, _parse_skill_file, _parse_skill_text
from .policy import agent_skills_dir, skill_digest

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# 敏感内容启发式（只报告「文件 + 行号 + 类别」，正文脱敏，不回传命中内容）。
_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("api_key", re.compile(r"\b(?:sk|pk|ghp|gho|xox[abp]|AKIA|AIza)[A-Za-z0-9_\-]{16,}")),
    ("bearer_token", re.compile(r"(?i)authorization\s*[:=]\s*[\"']?bearer\s+\S{8,}")),
    ("password", re.compile(r"(?i)\b(?:password|passwd|secret|token)\s*[:=]\s*[\"'][^\"'\s]{6,}[\"']")),
    ("home_path", re.compile(r"/Users/[A-Za-z0-9._\-]+|/home/[A-Za-z0-9._\-]+|C:\\\\Users\\\\[A-Za-z0-9._\-]+")),
)

_TEXT_SUFFIXES = {".md", ".txt", ".json", ".yaml", ".yml", ".py", ".js", ".ts", ".sh", ".toml", ".env", ".cfg", ".ini"}
_SCAN_MAX_BYTES = 512 * 1024


class ExclusiveSkillError(ValueError):
    """用户可读的失败原因（API 直接回给面板）。"""


def _root(agent_id: str) -> Path:
    root = agent_skills_dir(agent_id)
    if root is None:
        raise ExclusiveSkillError("invalid agent id")
    return root


def _skill_dir(agent_id: str, name: str) -> Path:
    if not _NAME_RE.match(name or ""):
        raise ExclusiveSkillError("skill name must match [a-z0-9][a-z0-9_-]{0,63}")
    root = _root(agent_id)
    d = root / name
    if d.is_symlink() or (d.exists() and d.resolve() != (root / name).resolve()):
        # 目录本身是链接：拒绝（专属根下的真实目录才可信）。
        raise ExclusiveSkillError("skill directory must be a real directory under the agent's skills root")
    return d


class SkillConflict(ExclusiveSkillError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def file_revision(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def exclusive_documents(agent_id: str) -> list[tuple[Skill, str]]:
    # 同一次读取用于解析、编辑和版本比较，保留 CRLF、末尾空白与 YAML 注释。
    out = []
    for p in sorted(_root(agent_id).glob("*/SKILL.md")):
        if p.parent.is_symlink() or p.is_symlink() or not p.is_file():
            continue
        try:
            raw = p.read_bytes().decode("utf-8")
            skill = _parse_skill_text(p, raw.replace("\r\n", "\n"))
        except (OSError, ValueError):
            continue
        if skill:
            skill.scope, skill.source_id = "agent", agent_id
            out.append((skill, raw))
    return out


def list_exclusive(agent_id: str) -> list[Skill]:
    return [skill for skill, _ in exclusive_documents(agent_id)]


def check_revision(agent_id: str, name: str, expected: str | None) -> None:
    if expected is None:
        return
    p = _skill_dir(agent_id, name) / "SKILL.md"
    if p.is_symlink() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != expected:
        raise SkillConflict("SKILL_REVISION_CONFLICT", "SKILL.md changed or was deleted. Reload before retrying.")


def read_exclusive(agent_id: str, name: str) -> Skill | None:
    p = _skill_dir(agent_id, name) / "SKILL.md"
    if p.is_symlink() or not p.is_file():
        return None
    try:
        s = _parse_skill_file(p)
    except (OSError, ValueError):
        return None
    if s:
        s.scope, s.source_id = "agent", agent_id
    return s


def write_exclusive(agent_id: str, name: str, body: str, *, expected_revision: str | None = None) -> Skill:
    """未指定版本时只允许新建。编辑需匹配 SKILL.md 全文版本。"""
    if not isinstance(body, str) or not body.strip():
        raise ExclusiveSkillError("body required")
    probe = _parse_frontmatter(body)
    if probe is None:
        raise ExclusiveSkillError("SKILL.md must start with a frontmatter block (--- … ---)")
    fm_name = str(probe.get("name") or "").strip()
    if fm_name and fm_name != name:
        raise ExclusiveSkillError(f"frontmatter name {fm_name!r} must equal directory name {name!r}")
    d = _skill_dir(agent_id, name)
    target = d / "SKILL.md"
    if expected_revision is None:
        try:
            d.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise SkillConflict("SKILL_EXISTS", "Skill already exists. Choose another name or edit it.") from exc
    else:
        check_revision(agent_id, name, expected_revision)
    # 同目录写临时文件，创建时不覆盖同名文件，编辑时原子替换。
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=d, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(body.encode("utf-8"))
        if expected_revision is None:
            try:
                target.hardlink_to(tmp)
            except FileExistsError as exc:
                raise SkillConflict("SKILL_EXISTS", "Skill already exists.") from exc
        else:
            check_revision(agent_id, name, expected_revision)
            tmp.chmod(target.stat().st_mode & 0o777)
            tmp.replace(target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        if expected_revision is None and not target.exists():
            # 创建失败只清理自己新建的空目录，保留并发写入的其他文件。
            try:
                d.rmdir()
            except OSError:
                pass
    skill_cache.invalidate()  # created / edited an agent-private skill file
    skill = _parse_skill_text(target, body.replace("\r\n", "\n"))
    assert skill is not None
    skill.scope, skill.source_id = "agent", agent_id
    return skill


def delete_exclusive(agent_id: str, name: str) -> bool:
    d = _skill_dir(agent_id, name)
    if not d.is_dir():
        return False
    shutil.rmtree(d)
    skill_cache.invalidate()
    return True


def _parse_frontmatter(body: str) -> dict | None:
    import yaml

    from .loader import _FRONTMATTER_RE

    m = _FRONTMATTER_RE.match(body.replace("\r\n", "\n"))
    if not m:
        return None
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ExclusiveSkillError(f"frontmatter is not valid YAML: {exc}") from exc
    return meta if isinstance(meta, dict) else None


def _scan_sensitive(d: Path) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    for f in sorted(integrity.iter_skill_files(d)):
        if f.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        try:
            if f.stat().st_size > _SCAN_MAX_BYTES:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for kind, rx in _SENSITIVE_PATTERNS:
                if rx.search(line):
                    flags.append({"file": str(f.relative_to(d)), "line": lineno, "kind": kind})
    return flags


def _tree_digest(d: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(integrity.iter_skill_files(d)):
        h.update(str(f.relative_to(d)).encode())
        h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()[:16]


def _tree_summary(d: Path) -> dict[str, Any]:
    files = sorted(integrity.iter_skill_files(d))
    return {
        "files": [str(f.relative_to(d)) for f in files][:200],
        "file_count": len(files),
        "bytes": sum(f.stat().st_size for f in files),
        "digest": _tree_digest(d),
    }


def affected_agents(name: str) -> list[dict[str, str]]:
    """发布后哪些角色会新看到这个技能：所有 inherit 且未 deny 该名的角色。"""
    from ..agents.registry import list_agents
    from .policy import normalize_skill_policy

    out: list[dict[str, str]] = []
    for cfg in list_agents():
        policy = normalize_skill_policy(cfg.skill_policy)
        if policy["mode"] == "inherit" and name not in policy["deny"]:
            out.append({"id": cfg.id, "name": cfg.name})
    return out


def preview_publish(agent_id: str, name: str) -> dict[str, Any]:
    """发布预览：专属原件摘要、敏感内容命中（脱敏）、重名冲突、影响范围。"""
    s = read_exclusive(agent_id, name)
    if s is None:
        raise ExclusiveSkillError(f"exclusive skill {name!r} not found")
    src = _skill_dir(agent_id, name)
    dest = paths.global_skills_dir() / name
    existing = None
    if (dest / "SKILL.md").exists():
        from .loader import _parse_skill_file

        cur = _parse_skill_file(dest / "SKILL.md")
        existing = {
            "name": name,
            "tree_digest": _tree_digest(dest),
            "scope": "global",
            "source_id": "local",
            "description": cur.description if cur else "",
            "digest": skill_digest(cur.body) if cur else "",
            "path": str(dest),
        }
    return {
        "source": {"scope": "agent", "source_id": agent_id, "name": name,
                   "description": s.description, "version": s.version,
                   "digest": s.digest(), "origin": "exclusive"},
        "target": {"scope": "global", "source_id": "local", "name": name, "path": str(dest),
                   "copy": "public copy (the exclusive original stays independent)"},
        "tree": _tree_summary(src),
        "sensitive": _scan_sensitive(src),
        "conflict": existing,
        "affected_agents": affected_agents(name),
    }


def publish(
    agent_id: str, name: str, *, confirm: bool = False, overwrite: bool = False,
    expected_tree: str | None = None, expected_target: str | None = None,
) -> dict[str, Any]:
    """确认发布：复制到公共库。重名且未 ``overwrite`` → 不覆盖、报告冲突。"""
    if not confirm:
        raise ExclusiveSkillError("publish requires explicit confirm after preview")
    s = read_exclusive(agent_id, name)
    if s is None:
        raise ExclusiveSkillError(f"exclusive skill {name!r} not found")
    src = _skill_dir(agent_id, name)
    dest = paths.global_skills_dir() / name
    backup: Path | None = None
    existed = dest.exists()
    if (expected_tree is not None and expected_tree != _tree_digest(src)) or (
        expected_target is not None and expected_target != (_tree_digest(dest) if existed else "")
    ):
        raise SkillConflict("PUBLISH_CHANGED", "Source or target changed. Preview again before publishing.")
    if existed:
        if not overwrite:
            return {"ok": False, "error": "conflict", "conflict": {"name": name, "path": str(dest)}}
        if dest.is_symlink() or not dest.is_dir():
            raise ExclusiveSkillError("global skill path is not a real directory; refusing to overwrite")
        # 被覆盖的公共副本先留一份备份（发布不得静默销毁用户已有的公共技能）。
        backup = paths.global_skills_dir() / f".{name}.bak-{_tree_digest(dest)}"
        if not backup.exists():
            shutil.copytree(dest, backup, symlinks=True)
    shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True, ignore=integrity.copy_exclusions)
    # 发布是用户显式确认过的动作：把公共副本的当前字节锚定为已确认基线，
    # 安装闸门之后仍能发现它被再次改动。

    integrity.confirm_skill(dest, scope="global", source_id="local", name=name)
    return {"ok": True, "name": name, "path": str(dest), "overwrote": existed,
            "backup": str(backup) if backup is not None else None}


__all__ = [
    "ExclusiveSkillError",
    "affected_agents",
    "delete_exclusive",
    "list_exclusive",
    "preview_publish",
    "publish",
    "read_exclusive",
    "write_exclusive",
]
