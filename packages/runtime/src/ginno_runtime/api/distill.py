"""Session → reusable asset distillation (V2 P1-2).

Most sessions are one-shot Q&A that sink without a trace. This turns a good
one into something reusable:

* ``skill`` — a draft SKILL.md built from the tool-call sequence (deterministic,
  no LLM call, so it never fails offline);
* ``kb`` — a Markdown card written into the knowledge vault's Raw folder;
* ``workflow`` — not implemented here: the existing
  ``POST /api/workflows/summarize-from-session`` already drafts one, the UI
  links to it.

The session meta records ``distilled_to`` so the UI can stop offering it.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ginno_runtime import jsonx as json

from .. import paths
from ..lang import t
from ..session_meta import _find_meta, _session_meta_patch

router = APIRouter()


class DistillRequest(BaseModel):
    kind: str = "skill"  # "skill" | "kb"


def _slug(text: str) -> str:
    s = str(text or "").strip().lower()
    s = re.sub(r"[^\w一-鿿-]+", "-", s, flags=re.UNICODE)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return (s or "session-skill")[:60]


def _messages(slug: str, session_id: str) -> list:
    from ..checkpointer import FileCheckpointer

    tup = FileCheckpointer(slug).get_tuple(
        {"configurable": {"thread_id": session_id}}
    )
    if not tup or not tup.checkpoint:
        return []
    return (tup.checkpoint.get("channel_values") or {}).get("messages") or []


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("text")
        )
    return ""


def _collect(messages: list) -> tuple[str, list[dict], list[str]]:
    first_user = ""
    steps: list[dict] = []
    tools: list[str] = []
    for m in messages:
        mt = getattr(m, "type", "")
        if mt == "human" and not first_user:
            t = _text(getattr(m, "content", "")).strip()
            if t and not t.startswith(("[turn context]", "[conversation summary]")):
                first_user = t
        for tc in getattr(m, "tool_calls", None) or []:
            name = str(tc.get("name") or "")
            if not name:
                continue
            if name not in tools:
                tools.append(name)
            args = json.dumps(tc.get("args") or {}, ensure_ascii=False)
            steps.append({"name": name, "args": args[:200]})
    return first_user, steps, tools


def _skill_md(name: str, title: str, description: str, steps: list[dict], tools: list[str], sid: str) -> str:
    lines = [
        "---",
        f"name: {name}",
        f"description: {description[:200]}",
        "trigger: user-invocable",
        f"tools: [{', '.join(tools[:8])}]",
        "---",
        "",
        f"# {title}",
        "",
        f"> 由会话 `{sid[:8]}` 于 {time.strftime('%Y-%m-%d')} 沉淀为草稿，使用前请按实际需要调整。",
        "",
        "## 工作流",
        "",
    ]
    if steps:
        for i, s in enumerate(steps[:20], 1):
            lines.append(f"{i}. `{s['name']}` — `{s['args']}`")
    else:
        lines.append("（该会话没有工具调用，请补充步骤。）")
    lines += [
        "",
        "## 完成标准",
        "",
        "按上面步骤执行，产出与原始会话一致的可用结果；遇到输入缺失时先询问用户。",
        "",
    ]
    return "\n".join(lines)


@router.post("/api/sessions/{session_id}/distill")
async def distill_session(session_id: str, req: DistillRequest) -> dict:
    found = _find_meta(session_id)
    if not found:
        raise HTTPException(
            status_code=404, detail={"ok": False, "error": "unknown session"}
        )
    meta, slug = found
    kind = (req.kind or "").strip()
    title = str(meta.get("title") or session_id)
    if kind == "skill":
        first_user, steps, tools = _collect(_messages(slug, session_id))
        name = _slug(title)
        target = paths.global_skills_dir() / name / "SKILL.md"
        if target.exists():
            name = f"{name}-{session_id[:6]}"
            target = paths.global_skills_dir() / name / "SKILL.md"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                _skill_md(
                    name,
                    title,
                    first_user or title,
                    steps,
                    tools,
                    session_id,
                ),
                encoding="utf-8",
            )
        except OSError as e:
            raise HTTPException(
                status_code=500, detail={"ok": False, "error": f"write failed: {e}"}
            ) from e
        # 蒸馏是用户显式动作：把写入的技能锚定为已确认基线（安装闸门）。
        from ..skills import integrity

        integrity.confirm_skill(target.parent, scope="global", source_id="local", name=name)
        _mark(meta, slug, session_id, "skill", str(target))
        return {"ok": True, "kind": "skill", "name": name, "path": str(target)}

    if kind == "kb":
        from ..knowledge.citations import strip_citation_block
        from ..knowledge.config import load_knowledge_config
        from ..knowledge.documents import create_page, vault_id, within
        from ..knowledge.frontmatter import dump_frontmatter, split_frontmatter
        from ..server_shared import turn_gate_busy
        from ..tools.builtin import _path_rw_lock

        cfg = load_knowledge_config()
        vault = Path(cfg.vault_path).expanduser().resolve()
        raw = within(vault, cfg.raw_dir) if cfg.raw_dir else None
        if not cfg.usable or not vault.is_dir() or raw is None or raw == vault:
            raise HTTPException(400, detail={"ok": False, "code": "raw_dir_required",
                                             "error": "Configure a Raw directory in Knowledge settings."})
        prefix = f"{time.strftime('%Y-%m-%d')}-{_slug(title)}"
        target = raw / f"{prefix}-{session_id[:8]}.md"

        def existing(path: Path) -> dict:
            return {"ok": True, "kind": "kb", "path": str(path), "page": path.relative_to(vault).as_posix(),
                    "vault_id": vault_id(vault), "reused": True}

        with _path_rw_lock(target).write_guard():
            latest, _ = _find_meta(session_id) or (meta, slug)
            for mark in reversed(latest.get("distilled_to") or []):
                if mark.get("kind") == "kb":
                    previous = within(raw, mark.get("path") or "")
                    if previous is not None and previous.is_file():
                        return existing(previous)
            legacy = raw / f"{prefix}.md"
            try:
                if legacy.is_file() and within(raw, legacy) == legacy:
                    fields, _ = split_frontmatter(legacy.read_text(encoding="utf-8", errors="replace"))
                    if fields.get("source_session") == session_id:
                        return existing(legacy)
                if target.is_file() and within(raw, target) == target:
                    return existing(target)
                # Streaming text can reach the client before the answer is checkpointed.
                messages = [] if turn_gate_busy(session_id) else _messages(slug, session_id)
                conclusion = next(
                    (text for message in reversed(messages) if getattr(message, "type", "") == "ai"
                     and (text := strip_citation_block(_text(message.content)).strip())),
                    "",
                )
                if not conclusion:
                    raise HTTPException(409, detail={
                        "ok": False,
                        "code": "answer_not_ready",
                        "error": t(
                            "Wait for the answer to finish before saving a raw draft.",
                            "请等回答保存后再生成原始草稿。",
                        ),
                    })
                first_user, steps, _ = _collect(messages)
                frontmatter = dump_frontmatter({
                    "title": title, "tags": ["distilled", "session"],
                    "source_session": session_id, "date": time.strftime("%Y-%m-%d"),
                })
                body = [f"# {title}", "", "## 问题", "", first_user or "（无首条用户消息）", "", "## 关键步骤", ""]
                body += [f"{i}. `{step['name']}` — `{step['args']}`" for i, step in enumerate(steps[:20], 1)]
                body += ["", "## 结论", "", conclusion, ""]
                create_page(target, frontmatter + "\n\n" + "\n".join(body))
            except FileExistsError:
                if within(raw, target) == target:
                    return existing(target)
                raise HTTPException(409, detail={"ok": False, "error": "The draft path already exists."}) from None
            except OSError as e:
                raise HTTPException(500, detail={"ok": False, "error": f"write failed: {e}"}) from e
            _mark(latest, slug, session_id, "kb", str(target))
        return {**existing(target), "reused": False}

    if kind == "workflow":
        return {
            "ok": True,
            "kind": "workflow",
            "hint": "POST /api/workflows/summarize-from-session",
        }

    raise HTTPException(
        status_code=400, detail={"ok": False, "error": f"unknown kind: {kind}"}
    )


def _mark(meta: dict, slug: str, session_id: str, kind: str, where: str) -> None:
    marks = list(meta.get("distilled_to") or [])
    marks.append({"kind": kind, "path": where, "at": time.time()})
    _session_meta_patch(slug, session_id, {"distilled_to": marks}, touch=False)
