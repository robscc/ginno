#!/bin/bash
# Compile and verify without launching AppKit or querying any permissions.
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:?absolute output directory}
GINNO_AX_SIGN=- bash build.sh "$out"
app="$out/GinnoAX.app"
/usr/bin/codesign --verify --strict -R '=identifier "io.ginno.desktop.ax"' "$app"
if /usr/bin/codesign --verify --strict -R '=identifier "io.ginno.wrong"' "$app" 2>/dev/null; then
  echo 'wrong identifier accepted' >&2
  exit 1
fi
xcrun swiftc -parse-as-library Policy.swift tests/Synthetic.swift -o "$out/PolicyTests"
"$out/PolicyTests"
