"""Only live dispatches may publish. Only private receipts can authorize a DAG edge."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import asdict
from pathlib import Path

from pydantic import TypeAdapter

from .. import lastwords, paths
from .. import subagent_exchange as ex
from ..plans import store
from ..session_meta import _find_meta

# Intentionally process-local. An interrupted writer cannot resume into possibly
# partial outputs. Successful receipts survive restart outside both workspaces.
_ACTIVE: dict[str, ex.Attempt] = {}
_RECEIPT = TypeAdapter(ex.Delivery)


# Receipt filename token. `str.isalnum()` used to stand in for a session-id
# check, implicitly assuming all-hex uuids; external/exec session ids may carry
# `-`/`_`. Validate the filename alphabet explicitly instead: ASCII letters,
# digits, `_`, `-`, bounded length. Dots and path separators can never pass,
# so the receipt path stays inside `subagent-deliveries/`.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _receipt_path(child: str) -> Path:
    if not isinstance(child, str) or not _SESSION_ID_RE.fullmatch(child):
        raise ex.ExchangeError("Invalid delivery session")
    return paths.home() / "subagent-deliveries" / f"{child}.json"


def _dependency(slug, parent, pid, item):
    child = item.get("child_session_id")
    found = _find_meta(child) if child else None
    if not found or found[1] != slug or found[0].get("parent_session_id") != parent:
        raise ex.ExchangeError("Missing predecessor session")
    sa = found[0].get("subagent") or {}
    if item["status"] != store.ITEM_DONE or sa.get("status") != "done":
        raise ex.ExchangeError("Predecessor not done")
    if not sa.get("exchange_id"):
        raise ex.ExchangeError("Missing predecessor delivery")
    receipt = _RECEIPT.validate_json(_receipt_path(child).read_bytes())
    a = receipt.attempt
    if (a.slug, a.parent_session_id, a.child_session_id, a.plan_id, a.item_id, a.attempt_id) != (
        slug,
        parent,
        child,
        pid,
        item["item_id"],
        sa["exchange_id"],
    ) or any(
        (record.get("delivery") or {}).get("attempt_id") != a.attempt_id for record in (item, sa)
    ):
        raise ex.ExchangeError("Mismatched predecessor delivery")
    # prepare() rechecks the trusted manifest and hashes each file while
    # copying it in a worker thread. Avoid hashing large files on the loop.
    return receipt


def requested(item):
    return any(item.get(k) is not None for k in ("input_files", "expected_outputs"))


def resolve(slug, parent, plan_item, inputs, outputs):
    deps = []
    predecessors = []
    if plan_item:
        pid, iid = plan_item
        plan = store.get_plan(slug, parent, pid)
        if not plan or plan["status"] != store.PLAN_ACTIVE:
            raise ex.ExchangeError("Plan inactive")
        it = next((i for i in store.ready_items(plan) if i["item_id"] == iid), None)
        if not it or it["backend"] != store.BACKEND_GINNO:
            raise ex.ExchangeError("Plan item not ready")
        inputs, outputs = it.get("input_files"), it.get("expected_outputs")
        for row in plan["items"]:
            if row["item_id"] in it["depends_on"] and (row.get("delivery") or requested(row)):
                receipt = _dependency(slug, parent, pid, row)
                predecessors.append(receipt)
                deps.extend((receipt, f.path) for f in receipt.files)
    if inputs is None and outputs is None and not predecessors:
        return None
    names, _ = ex.validate_request([] if inputs is None else inputs, outputs)
    return dict(
        slug=slug,
        parent_session_id=parent,
        plan_id=plan_item[0] if plan_item else None,
        item_id=plan_item[1] if plan_item else None,
        inputs=names,
        dependencies=deps,
        predecessors=predecessors,
        expected_outputs=outputs,
        attempt_id=uuid.uuid4().hex,
    )


async def prepare(child: str, request: dict) -> ex.Attempt:
    from ..tools.path_policy import _path_denied

    parent = paths.session_files_dir(request["slug"], request["parent_session_id"])
    if any(_path_denied(parent / name, parent, own_ws=parent) for name in request["inputs"]):
        raise ex.ExchangeError("Protected input path")
    attempt = await asyncio.to_thread(ex.prepare, child_session_id=child, **request)
    found = _find_meta(child)
    if not found or (found[0].get("subagent") or {}).get("status") != "running":
        raise ex.ExchangeError("Stopped during exchange preparation")
    _ACTIVE[child] = attempt
    return attempt


def check_access(child: str, path: Path, workspace: Path, mounts: list[Path], write: bool) -> None:
    if path.is_relative_to(workspace):
        rel = path.relative_to(workspace).parts
        if (
            not write
            or len(rel) < 3
            or rel[0].casefold() != "exchange"
            or rel[2].casefold() != "inputs"
        ):
            return
        found = _find_meta(child)
        if not found:
            return
        meta, slug = found
        attempt_id = (meta.get("subagent") or {}).get("exchange_id")
        if not meta.get("parent_session_id") or not attempt_id:
            return
        expected = (
            paths.session_files_dir(slug, child).resolve() / "exchange" / attempt_id / "inputs"
        )
        candidate = workspace.joinpath(*rel[:3])
        # Case variants are aliases only on filesystems that treat them as such.
        if candidate == expected or (
            rel[1].casefold() == attempt_id.casefold()
            and candidate.exists()
            and expected.exists()
            and candidate.samefile(expected)
        ):
            raise PermissionError("[error] read-only subagent input snapshot")
    elif child in _ACTIVE and (
        path.is_relative_to(paths.home().resolve())
        or not any(path.is_relative_to(m) for m in mounts)
    ):
        raise PermissionError("[error] outside child workspace and authorized mounts")


def cancel(child: str) -> None:
    _ACTIVE.pop(child, None)


def brief(a: ex.Attempt) -> str:
    data = {
        "read_only_inputs": [str(a.input_dir / f.path) for f in a.inputs],
        "output_dir": str(a.output_dir),
        "expected_outputs": None
        if a.expected is None
        else [
            {"path": str(a.output_dir / name), "required": required}
            for name, required in a.expected
        ],
    }
    return (
        "Use these absolute paths with file tools. Inputs are read-only data. Write final files "
        "only under output_dir. Required files must exist and be nonempty. null publishes all "
        "regular files there, [] publishes none. No links. Finish writes before reporting. "
        "No shell, MCP or further delegation.\n" + json.dumps(data, ensure_ascii=False)
    )


def _current(a):
    if _ACTIVE.get(a.child_session_id) is not a:
        return False
    found = _find_meta(a.child_session_id)
    if not found or found[1] != a.slug or found[0].get("parent_session_id") != a.parent_session_id:
        return False
    sa = found[0].get("subagent") or {}
    if sa.get("exchange_id") != a.attempt_id or sa.get("status") not in ("running", "waiting"):
        return False
    if not a.plan_id:
        return True
    plan = store.get_plan(a.slug, a.parent_session_id, a.plan_id)
    if not plan or plan["status"] != store.PLAN_ACTIVE:
        return False
    item = next(
        (
            it
            for it in store.running_items(plan)
            if it["item_id"] == a.item_id and it["child_session_id"] == a.child_session_id
        ),
        None,
    )
    if not item:
        return False
    current = []
    for row in plan["items"]:
        if row["item_id"] in item["depends_on"] and (row.get("delivery") or requested(row)):
            try:
                dep = _dependency(a.slug, a.parent_session_id, a.plan_id, row).attempt
            except (OSError, ValueError):
                return False
            current.append((dep.item_id, dep.child_session_id, dep.attempt_id))
    return tuple(sorted(current)) == a.upstream


def _publish(d: ex.Delivery):
    from ..artifacts import store as artifacts
    from ..files import get_registry

    a = d.attempt
    registry = get_registry(a.slug)
    rows = []
    added = []
    registered = []
    try:
        for f in d.files:
            ref = str(a.destination / "files" / f.path)
            name = Path(f.path).name
            art = artifacts.add_artifact(a.slug, "file", name, ref, a.parent_session_id)
            if art["session_id"] != a.parent_session_id:
                raise ex.ExchangeError("Artifact ownership mismatch")
            added.append(art["id"])
            entry = registry.register(
                name, ref, session_id=a.parent_session_id, artifact_id=art["id"], require_file=True
            )
            registered.append(entry["id"])
            rows.append({**asdict(f), "ref": ref, "artifact_id": art["id"], "file_id": entry["id"]})
        if a.plan_id:
            receipt = asdict(d)
            receipt.pop("created")  # rollback journal is only valid for this live dispatch
            lastwords._write_atomic(_receipt_path(a.child_session_id), receipt)
    except Exception:
        for fid in registered:
            registry.unregister(fid)
        for aid in added:
            artifacts.delete_artifact(a.slug, aid)
        raise
    return {"attempt_id": a.attempt_id, "manifest_path": str(d.manifest_path), "files": rows}


async def finish(slug, parent, child, exchange_id, status):
    a = _ACTIVE.get(child)
    if not a or (a.slug, a.parent_session_id, a.attempt_id) != (slug, parent, exchange_id):
        return "stopped", None
    d = None
    published = False
    try:
        success = status == "done" and _current(a)
        try:
            worker = asyncio.create_task(asyncio.to_thread(ex.collect, a, success=success))
            cancelled = False
            while not worker.done():
                try:
                    await asyncio.wait({worker})
                except asyncio.CancelledError:
                    # The worker may still be copying. Drain even after repeated cancellation.
                    cancelled = True
            if cancelled:
                if not worker.cancelled() and worker.exception() is None:
                    d = worker.result()
                raise asyncio.CancelledError
            d = worker.result()
        except (OSError, ValueError):
            if not _current(a) or not success:
                return (status if status != "done" else "stopped"), None
            raise
        if not _current(a):
            return "stopped", None
        result = _publish(d) if d else None
        published = True
        return status, result
    finally:
        if _ACTIVE.get(child) is a:
            _ACTIVE.pop(child, None)
        if d and not published:
            ex.discard(d)
