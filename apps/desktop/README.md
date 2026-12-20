# @ginno/desktop

Tauri shell — spawns the Python sidecar and hosts the Next.js webview.

## Dev

```bash
pnpm --filter @ginno/desktop tauri dev
```

Requires:
- Rust toolchain (`rustup`)
- The Next.js web app on `:3000` (Tauri auto-runs `beforeDevCommand`)
- The Python sidecar on `:8787` (`pnpm dev:runtime` in another terminal)

## Tray panel (macOS left click)

One renderer, one fallback, one tray click (`src/rune_panel/` owns the routing):

1. **Rune helper** — `ginno-tray-panel-helper`, a separate process
   (`crates/tray-panel-helper`, Rune pinned to one revision). The shell spawns
   it on the first left click with `--socket ~/.ginno/run/tray-panel-<pid>.sock`
   and speaks one JSON line per connection (`open` / `close` / `theme` /
   `data`, reply `ok` / `err …`). Button presses come back on its stderr
   (`helper: action tasks|main-window|quit`) and run the same bridges as the
   tray menu. The helper is killed on app exit — there is no `quit` packet.
2. **Native NSMenu fallback** — whenever the helper binary is missing, fails
   to start, or dies, the same left click pops the tray's own menu
   (`rune_panel::show_native_menu`, the one right-click opens), so every
   entry stays reachable. This is the behaviour for bare checkouts and
   current bundles, because the helper is **not** in `bundle.resources` yet;
   after a failed start the next 30 s of clicks go straight to the menu, then
   the helper is retried.

The in-process objc2/AppKit panel that used to be the fallback
(`src/tray_panel/`) was removed on 2026-12-20 (its full control tree crashed
the shell — see commit 9f9cc4ca — and it was a second renderer for the same
UI). The shell's only AppKit code now is `pin.rs` (objc 0.2 window flags) and
`voice_shortcut.rs` (objc2-app-kit NSEvent monitor).

Build the helper for a dev checkout (`tauri dev` picks it up from the
crate's `target/debug`):

```bash
make tray-panel-helper          # needs the 1.99.1 toolchain (rustup auto-installs)
```

Override discovery with `GINNO_TRAY_PANEL_HELPER=/path/to/ginno-tray-panel-helper`.
Known gaps of the helper panel: no outside-click dismissal, no Escape.

## Production build

```bash
# 1. Build the Python sidecar binary
pnpm build:runtime

# 2. Copy it into the binaries dir with target-triple suffix
cp packages/runtime/dist/ginno-runtime apps/desktop/binaries/ginno-runtime-$(rustc -vV | grep host | awk '{print $2}')

# 3. Build the desktop app
pnpm --filter @ginno/desktop tauri build
```

Outputs land in `apps/desktop/target/release/bundle/`.

## Architecture

```
Tauri (Rust)
  ├── spawns ginno-runtime (Python sidecar)  [release only]
  ├── serves ../web/out as webview           [release]
  └── loads http://localhost:3000 in dev     [dev]
```

Frontend talks to the sidecar via HTTP/WebSocket on `127.0.0.1:8787`.

The menu bar has a **Debug** submenu (release and `tauri dev`):

- **重启后端** (`⌘⌥R`) — kill the listener on :8787 if it is ours
  (`ginno-runtime` or `uvicorn ginno_runtime.server`) and spawn a fresh one.
  Release reloads the webview onto splash → `http://127.0.0.1:8787/`.
  Dev leaves the webview on `:3000` and lets ChatStream reconnect.
- Open `sidecar.log` / `shell.log`, reveal `~/.ginno/logs` or `~/.ginno`.
- **重新加载界面** (`⌘R`) — release navigates to the sidecar origin; dev
  `location.reload()`.
