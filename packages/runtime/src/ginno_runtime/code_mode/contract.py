"""Request-scoped native REPL binding and graph-owned authorization metadata."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from ..lang import t

META_KEY = "ginno_code_mode"
AUTH_KEY = "ginno_code_mode_authorization"
CONTRACT_VERSION = 1
REPL_NAME = "repl"
MAX_RESULT = 16 * 1024
INNER_RETURNS = {
    "bash": "dict",
    "glob_files": "str",
    "grep_files": "str",
    "read_file": "str",
    "write_file": "dict",
}


def native_session_enabled(
    session_type: str | None,
    *,
    remote_peer: str | None = None,
    channel: str | None = None,
    restricted_exec: bool = False,
) -> bool:
    """Use the native graph for local sessions with the standard execution surface."""
    if restricted_exec or (remote_peer or "").strip() or channel or session_type in {"channel", "delegation", "a2a"}:
        return False
    # The isolated CLI prototype has its own tool with the same name.
    from ..tools.code_mode_tools import code_mode_enabled as legacy_enabled

    return not legacy_enabled()


class ReplArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: str = Field(description="Python cell, with the result as the last expression.")
    timeout_s: int = Field(default=120, ge=1, le=120)

    @classmethod
    def validate_call(cls, args: dict) -> None:
        parsed = cls.model_validate(args)
        if len(parsed.code.encode("utf-8")) > 32 * 1024:
            raise ValueError("Python source exceeds 32 KiB")


class NativeRepl(StructuredTool):
    """Registration identity for the graph-managed provider tool."""


def build_native_repl() -> NativeRepl:
    return NativeRepl(name=REPL_NAME, args_schema=ReplArgs, description="Execute a Python cell.")


def executor_available() -> bool:
    from .runner import executor_available as probe

    return probe()


def inner_catalog(tools, permitted) -> dict:
    from ..tools.native_result import native_supported

    return {
        tool.name: tool
        for tool in tools
        if tool.name in INNER_RETURNS and permitted(tool.name) and native_supported(tool)
    }


def validate_inner_args(tool, args: dict) -> None:
    schema = tool.tool_call_schema
    if not isinstance(args, dict) or args.keys() - schema.model_fields.keys():
        raise ValueError("unexpected arguments")
    schema.model_validate(args, strict=True)


def fingerprint(value) -> str:
    encoded = json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def native_call_ids(message) -> tuple[str, ...]:
    metadata = message.additional_kwargs.get(AUTH_KEY) if message is not None else None
    if not isinstance(metadata, dict) or metadata.get("version") != CONTRACT_VERSION:
        return ()
    return tuple(metadata.get("callIds") or ())


# Keep system routing and the tool description aligned with the pinned Monty worker.
_IMPORT_HINT_EN = (
    "Only a subset of the standard library is available. Do not import difflib, subprocess, "
    "shutil, glob or urllib in repl. Use the listed tools for host operations. "
)
_IMPORT_HINT_ZH = (
    "解释器仅支持部分标准库。不要在 repl 中导入 difflib、subprocess、shutil、glob 或 urllib。"
    "访问宿主请使用列出的工具。"
)


def system_route_text() -> str:
    return t(
        "When a task has dependent steps that can be expressed as code, submit one Python cell "
        "via repl. Use earlier results to drive later reads, loops, and filters. Use a direct tool "
        "call when it provides the evidence in one step. If the next step needs a fresh judgment, "
        "finish the cell and return the evidence needed for that decision. "
        "Code Mode does not support thread pools. Do not import or use concurrent.futures "
        "or ThreadPoolExecutor in repl. Use a for loop to call built-in tools sequentially. "
        + _IMPORT_HINT_EN,
        "当任务包含可以用代码表达的连续步骤时，把它们写成一段 Python，通过一次 repl 工具调用提交。"
        "用前一步的结果驱动后续读取、循环或筛选。若一次普通工具调用就能得到所需证据，直接使用它。"
        "若下一步需要重新判断，结束当前单元，返回作出该判断所需的证据。"
        "Code Mode 不支持线程池。不要在 repl 中导入或使用 concurrent.futures 或 ThreadPoolExecutor。"
        "批量调用内置工具时，用 for 循环逐个执行。"
        + _IMPORT_HINT_ZH,
    )


def _declaration(name: str, schema: dict) -> str:
    properties = schema.get("properties", {})
    required = schema.get("required", ())
    types = {"string": "str", "integer": "int", "boolean": "bool", "number": "float"}
    fields = []
    for field, attrs in properties.items():
        parameter = f"{field}: {types.get(attrs.get('type'), 'value')}"
        if field not in required and "default" in attrs:
            default = (
                repr(attrs["default"])
                if not isinstance(attrs["default"], str)
                else json.dumps(attrs["default"])
            )
            parameter += f" = {default}"
        fields.append(parameter)
    return f"{name}({', '.join(fields)}) -> {INNER_RETURNS[name]}"


def bind_contract(repl: NativeRepl, inner: Mapping[str, dict]) -> NativeRepl:
    result_limit = f"{MAX_RESULT // 1024} KiB"
    parts = [
        t(
            "Run one Python cell. Invoke the built-ins listed below with tool(name, args). "
            "Results go directly to Python. Variables can be reused in later cells while the "
            "interpreter remains valid. Reload needed data when the host reports an interpreter reset. "
            "Thread pools (concurrent.futures) and globals() are unavailable in the interpreter. "
            "Use a loop for built-in calls and regular dictionaries to keep data. "
            + _IMPORT_HINT_EN
            + f"The last expression returns JSON with a {result_limit} UTF-8 limit. "
            "Keep raw data in variables and return only counts, paths, line numbers, record IDs or a few short samples. "
            "An oversized result is compacted on the host, not rejected: the `_ginno_truncated` envelope names "
            "the methods used and what was omitted, while the full values stay in the interpreter for the next cell. "
            "Same-shaped rows may come back as a TOON table: a `[n]{col,col}:` header, then one comma-separated "
            "row per line; a `#` line marks the rows that were omitted. "
            "Report what remains unverified after errors, "
            "denials or truncation. The host pauses for approval and resumes the same call.",
            "执行一个 Python 单元。用 tool(name, args) 调用下列内置工具。结果直接交给 Python。"
            "在同一有效解释器中可以复用前一单元的变量；宿主报告解释器重置后，重新载入数据。"
            "解释器不支持线程池（concurrent.futures）和 globals()。用循环调用内置工具，用普通字典保存数据。"
            + _IMPORT_HINT_ZH
            + f"末行表达式返回的 JSON 按 UTF-8 计，上限为 {result_limit}。"
            "将原始数据留在变量里，末行只返回计数、路径、行号、记录 ID 或少量短样例。"
            "结果超限时由宿主压缩而非拒绝：`_ginno_truncated` 信封列出所用方法与省略量，完整值仍留在解释器里供下一单元使用。"
            "同构的行列表可能以 TOON 表格返回：首行 `[行数]{列,列}:`，其后每行一条、以逗号分隔；`#` 开头的行标出省略的行数。"
            "遇到错误、拒绝或截断时交代尚未核实的范围。审批由宿主挂起并恢复原调用。",
        ),
        t("Available built-ins", "可用内置工具"),
    ]
    parts.extend(_declaration(name, inner[name]) for name in sorted(inner))
    if "write_file" in inner:
        parts.append(
            t(
                "write_file returns path and bytes_written (actual UTF-8 bytes). Confirm completion from a successful receipt.",
                "write_file 返回 path 和 bytes_written（实际 UTF-8 字节数）。用成功回执确认写入完成。",
            )
        )
    if "bash" in inner:
        parts.append(
            t(
                "bash returns exit_code, stdout, stderr, timed_out, stdout_truncated and stderr_truncated. "
                "Check exit_code and timed_out. If the outcome is uncertain, pause subsequent operations "
                "and report what needs verification.",
                "bash 返回 exit_code、stdout、stderr、timed_out、stdout_truncated 和 stderr_truncated。"
                "检查退出码和超时。若结果待核实，暂停后续操作并说明需要核对的对象。",
            )
        )
    if "read_file" in inner:
        parts.append(
            t("Example", "示例") + "\n"
            'paths = tool("read_file", {"path": "reports/list.txt"}).splitlines()\n'
            "failures = []\n"
            "for path in paths:\n"
            '    for number, line in enumerate(tool("read_file", {"path": path}).splitlines(), 1):\n'
            '        if line.startswith("FAIL "):\n'
            "            failures.append([path[:200], number, line[5:125]])\n"
            '{"checked": len(paths), "failure_count": len(failures), "samples": failures[:5]}'
        )
    return repl.model_copy(update={"description": "\n".join(parts)})


def run_id_for(project_slug: str, session_id: str, assistant_id: str, call_id: str) -> str:
    keys = [project_slug, session_id, assistant_id, call_id]
    encoded = json.dumps(keys, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def path_identity(raw):
    from pathlib import Path

    if not raw:
        return None
    path = Path(raw).expanduser()
    try:
        path = path.resolve()
        info = path.stat()
        return str(path), info.st_dev, info.st_ino
    except (OSError, RuntimeError):
        return (str(path), None, None)


def operation_scope(cwd, name: str, args: dict) -> str:
    key = {
        "read_file": "path",
        "write_file": "path",
        "glob_files": "root",
        "grep_files": "root",
    }.get(name)
    target = None
    if key:
        try:
            argument = args.get(key, "")
            path = cwd / (argument.strip() if key == "root" else argument)
            resolved = path.resolve()
            target = (
                str(resolved),
                path_identity(resolved if key == "root" else resolved.parent),
            )
            if name == "write_file":
                from ..hooks.prepare import version
                target += (version(resolved),)
        except (OSError, RuntimeError, TypeError, ValueError):
            target = "unresolvable"
    return fingerprint((path_identity(cwd), target))
