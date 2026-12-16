"""Only included in a separate pytest PyInstaller build. Never stage this build."""

import asyncio
import os
from pathlib import Path


def install():
    from ginno_runtime import cua_native
    from ginno_runtime.tools.external_agents import dsh_cua as dsh

    root = Path(os.environ["GINNO_HOME"]).resolve(strict=True)
    peer = root / "cua-peer"
    if not (
        root == Path.home().resolve()
        and os.environ.get("GINNO_FAKE_LLM") == "1"
        and peer.is_file()
        and (root / "cua-test-only").is_file()
    ):
        raise RuntimeError("This binary requires an isolated CUA test fixture")

    async def launch():
        proc = await asyncio.create_subprocess_exec(
            str(peer),
            "native",
            cwd=root,
            env={"HOME": str(root), "GINNO_HOME": str(root)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        return cua_native._Pipe(proc)

    cua_native._Pipe.launch = staticmethod(launch)
    dsh._CLI = peer
    dsh._check = lambda *_: (dsh.Capabilities(), 1)
    dsh._grant = lambda *_: 1


install()
