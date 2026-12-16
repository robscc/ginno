#!/bin/bash
# Run from packages/runtime after make runtime. Keep the test executable outside dist.
set -euo pipefail
out=${1:?absolute temporary output path}
[[ "$out" == /* && "$out" != "$PWD"* ]]
mkdir -p "$out"
python3 - "$out" <<'PY'
from pathlib import Path
import sys
root = Path.cwd()
spec = Path('ginno-runtime.spec').read_text()
assert spec.count('runtime_hooks=[]') == 1
spec = spec.replace('runtime_hooks=[]', f"runtime_hooks=[{str(root / 'tests/e2e/_cua_test_hook.py')!r}]")
spec = spec.replace("'bin/ginno-runtime.py'", repr(str(root / 'bin/ginno-runtime.py')))
Path(sys.argv[1], 'test-peer.spec').write_text(spec)
PY
uv run --locked --group test --extra docs pyinstaller --distpath "$out/dist" --workpath "$out/build" "$out/test-peer.spec"
