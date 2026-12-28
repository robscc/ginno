#!/bin/sh
set -eu
cd "$(dirname "$0")"
rev=d6e6e6d1f061aac503bfa3dcb37367d89264f025
if [ ! -d .upstream ]; then
  tmp=$(mktemp -d "$PWD/.install.XXXXXX")
  trap 'rm -rf "$tmp"' EXIT
  git init -q "$tmp"
  git -C "$tmp" fetch --depth=1 https://github.com/jgraph/drawio-mcp.git "$rev"
  git -C "$tmp" checkout --detach -q "$rev"
  mv "$tmp" .upstream
  trap - EXIT
fi
test "$(git -C .upstream rev-parse HEAD)" = "$rev" || { echo 'Unexpected upstream version' >&2; exit 1; }
npm ci --prefix .upstream/mcp-app-server --omit=dev --ignore-scripts --no-audit --no-fund
node --input-type=module -e 'console.log(JSON.stringify({mcpServers:{"drawio-official":{transport:"stdio",command:process.execPath,args:[process.cwd()+"/server.mjs"]}}},null,2))'
