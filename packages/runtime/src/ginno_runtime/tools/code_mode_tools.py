"""Legacy REPL tool for the explicit isolated headless benchmark.

``GINNO_CODE_MODE=1`` opts in within ``ginno exec --no-attach``. This tool
retains the prototype function body, explicit return and direct dispatch.
Interactive graphs bind the separate native contract from ``code_mode.contract``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable

from langchain_core.tools import tool


def code_mode_enabled() -> bool:
    argv = sys.argv[1:]
    return bool(
        os.environ.get("GINNO_CODE_MODE") == "1"
        and argv[:1] == ["exec"]
        and (os.environ.get("GINNO_EXEC_NO_ATTACH") == "1" or "--no-attach" in argv)
    )


def build_code_mode_tools(
    workspace: str | None = None,
    context_dirs: list[dict] | None = None,
    primary_path: str | None = None,
    *,
    load_shell_env: Callable[[], dict[str, str]] | None = None,
    session_id: str | None = None,
) -> list:
    if not code_mode_enabled():
        return []

    from ..code_mode import run_repl
    from .builtin import build_builtin_tools

    @tool
    def repl(code: str, timeout_s: int = 120) -> str:
        """Execute a Python orchestration script that calls multiple tools in
        ONE step, returning only the final value (Code Mode).

        Use this when a task needs several tool calls (search → read → edit →
        run → verify). Write Python; call tools via ``tool(name, args_dict)``;
        intermediate results stay in the script (NOT returned to you); end
        with ``return <small summary>``. Available inner tools: read_file,
        write_file, glob_files, grep_files, edit_file, bash — same args as the
        standalone tools. Example:

            hits = tool("grep_files", {"pattern": "retryPolicy", "path": "src"})
            target = hits.splitlines()[0].split(":")[0]
            ed = tool("edit_file", {"path": target, "old": "x: 3", "new": "x: 5"})
            out = tool("bash", {"command": "pytest -q"})
            return {"edited": target, "ok": "passed" in out}

        Prefer this over many separate tool calls for multi-step work: it cuts
        round-trips and keeps large intermediate output out of the context.
        """
        # 内层工具集：与外层同 workspace/挂载绑定的真实内置工具。session_id
        # 透传仅为授权版本收紧（session_scope）；baseline 首写即赢，外层
        # 已快照过的文件不会重复快照。
        inner = build_builtin_tools(
            workspace, context_dirs=context_dirs, primary_path=primary_path, load_shell_env=load_shell_env,
            session_id=session_id,
        )
        dispatch = {t.name: (lambda args, _t=t: _t.invoke(args)) for t in inner}
        res = run_repl(code, dispatch, timeout_s=float(timeout_s))
        return res.to_tool_output()

    return [repl]
