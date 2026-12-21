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

One renderer: **Rune** (`src/rune_panel/` owns the lifecycle, the helper does
the drawing). There is no in-process AppKit panel.

- `ginno-tray-panel-helper` is a separate process (`crates/tray-panel-helper`,
  Rune pinned to one revision). The shell spawns it on the first left click
  with `--socket <GINNO_HOME>/run/tray-panel-<pid>.sock` and speaks one JSON
  line per connection (`open` / `close` / `theme` / `lang` / `data`, reply
  `ok` / `err …`). `data` is a summary pulled from `/api/running`,
  `/api/sessions?project_slug=default` and `/api/usage/overview?days=7` — ids,
  titles, counts, never message bodies. Button presses come back on its
  stderr (`helper: action tasks|main-window|quit|dismiss|open-session <id>|
  stop-session <id>`) and run the same bridges as the tray menu. The helper
  is killed on app exit — there is no `quit` packet.
- Helper binary missing / fails to start / dies → the left click opens the
  main window and the reason lands in `shell.log` (`make tray-panel-helper`
  builds it). Right click still gives the full menu.
- The panel is pure `rune-kit` components on `rune-theme-opencode` tokens
  (dark / light) plus a paper-and-ink Pixel kit; labels follow
  `settings.json` language (`lang`). Escape closes it once it has been
  clicked (Rune `KeyPolicy::OnDemand`); outside-click dismissal is not
  available in the pinned Rune revision on macOS.

Build the helper for a dev checkout (`tauri dev` picks it up from the
crate's `target/debug`):

```bash
make tray-panel-helper          # needs the 1.99.1 toolchain (rustup auto-installs)
```

Override discovery with `GINNO_TRAY_PANEL_HELPER=/path/to/ginno-tray-panel-helper`.
The helper is **not** in `bundle.resources` yet, so a packaged app falls back
to the main window until it is.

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
