#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
out=${1:?absolute staging directory required}
[[ $out == /* ]]
app="$out/GinnoAX.app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/"
xcrun swiftc -swift-version 5 -O -target "$(uname -m)-apple-macos14.2" -parse-as-library ./*.swift -o "$app/Contents/MacOS/GinnoAX"
/usr/bin/codesign --force --options runtime --timestamp=none --sign "${GINNO_AX_SIGN:--}" "$app"
/usr/bin/codesign --verify --strict --verbose=2 "$app"
