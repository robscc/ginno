#!/bin/bash
# Isolated browser experiment. Never points at the normal Ginno sidecar.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "${1:-}" == --native-test ]]; then
  shift
  exec /bin/bash cef-lab/native-probe/run.sh "$@"
fi
lab="$PWD/target/cef-lab"
mkdir -p "$lab"
python3 ../../scripts/package_browser.py prepare
sdk="$PWD/target/ginno-cef/$(cat target/ginno-cef/sdk-path)"
if [[ "${REUSE_LAB_WEB:-0}" != 1 ]]; then
  NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_GINNO_CEF_LAB=1 GINNO_NEXT_EXPORT_DIR=.ginno-export-ceflab pnpm --dir ../web exec next build
fi
test -f ../web/.ginno-export-ceflab/index.html
xcrun clang -fobjc-arc -fblocks -Wall -Werror -I"$sdk" -DGINNO_CEF_LAB -c browser/pane.m -o "$lab/pane.o"
xcrun clang -fobjc-arc -fblocks -Wall -Werror -c browser/ControlOverlay.m -o "$lab/ControlOverlay.o"
xcrun clang -fobjc-arc -fblocks -Wall -Werror -c cef-lab/restore_store.m -o "$lab/restore_store.o"
if [[ "${1:-}" == --handoff-test ]]; then
  xcrun clang -fobjc-arc -fblocks -Wall -Werror -framework Cocoa -framework QuartzCore \
    -Ibrowser cef-lab/check_overlay.m "$lab/ControlOverlay.o" -o "$lab/check-overlay"
  "$lab/check-overlay"
fi
xcrun clang -Wall -Werror -I"$sdk" browser/helper.c -o "$lab/helper"
export TAURI_CONFIG='{"identifier":"local.ginno.PanelProbe","build":{"frontendDist":"../web/.ginno-export-ceflab"},"app":{"windows":[]},"bundle":{"resources":[]}}'
export CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0
fingerprint="$(shasum -a 256 cef-lab/restore_store.m browser/pane.m browser/ControlOverlay.{h,m} target/ginno-cef/sdk-path ../web/.ginno-export-ceflab/index.html | shasum -a 256 | cut -c1-16)"
cargo +1.99.1 rustc --offline --example cef-window --features cef-window-lab -j 5 -- \
  -C "metadata=$fingerprint" -C "link-arg=$lab/restore_store.o" -C "link-arg=$lab/pane.o" -C "link-arg=$lab/ControlOverlay.o" -l framework=QuartzCore -L "framework=$sdk/Release" -l 'framework=Chromium Embedded Framework' -l framework=WebKit -l framework=Cocoa

scratch="$(mktemp -d "$lab/launch.XXXXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
stage="$PWD/cef-lab/stage.py"
repo="$(cd ../.. && pwd -P)"
python="${LAB_PYTHON:-$repo/packages/runtime/.venv/bin/python}"
if [[ ! -x "$python" ]]; then
  main_worktree="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"
  python="$main_worktree/packages/runtime/.venv/bin/python"
fi
[[ -x "$python" ]] || { echo "Set LAB_PYTHON to the Ginno Runtime Python executable" >&2; exit 2; }
cd "$scratch"
python3 "$stage"
mkdir -p "$scratch/home/.ginno"
env -i PATH="$PATH" HOME="$scratch/home" TMPDIR="$scratch" GINNO_HOME="$scratch/home/.ginno" \
  PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/Library/Caches/ms-playwright}" \
  PYTHONPATH="$repo/packages/runtime/src" PYTHONDONTWRITEBYTECODE=1 \
  "$python" "$(dirname "$stage")/launch.py" "$@"
