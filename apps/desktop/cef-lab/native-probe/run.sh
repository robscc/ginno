#!/bin/bash
# Only the local AppKit fixture and the pinned SDK are needed for this test.
set -euo pipefail
if [[ $# -ne 0 || "$(uname -sm)" != "Darwin arm64" ]]; then
  echo "Usage on Apple Silicon: bash apps/desktop/cef-lab/run.sh --native-test" >&2
  exit 2
fi
cd "$(dirname "$0")/../.."
python3 ../../scripts/package_browser.py prepare
build="$PWD/target/ginno-cef"
sdk="$build/$(cat "$build/sdk-path")"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/ginno-native-probe.XXXXXXXXXX")"
scratch="$(cd "$scratch" && pwd -P)"
trap 'rm -rf -- "$scratch"' EXIT
xcrun clang -fobjc-arc -fblocks -Wall -Werror -mmacosx-version-min=13.0 \
  -I"$sdk" -F"$sdk/Release" -framework 'Chromium Embedded Framework' \
  -framework Cocoa -framework WebKit cef-lab/native-probe/main.m -o "$scratch/probe"
stage="$PWD/cef-lab/stage.py"
cd "$scratch"
python3 "$stage" --binary probe --helper "$build/Ginno Helper"
mkdir home isolated-profile
env -i PATH=/usr/bin:/bin HOME="$PWD/home" TMPDIR="$PWD/" \
  ./PaneLab.app/Contents/MacOS/PaneLab
