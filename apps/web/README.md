# @ginno/web

Next.js UI for Ginno. The packaged sidecar serves the static export, REST API, and WebSocket from the same loopback origin. The Tauri WebView loads that origin.

## Develop

Run the runtime and the standalone Next.js development server in separate terminals from the repository root.

```bash
pnpm dev:runtime
NEXT_PUBLIC_RUNTIME_PORT=8787 pnpm --filter @ginno/web dev
```

The development UI runs on port 3000. The override points its API and WebSocket client to the sidecar on port 8787.

## Build (static export)

```bash
pnpm --filter @ginno/web build
# → ./out/
```

## Lint policy

`next lint` runs as part of `next build`, so every warning below shows up in
`make app` output — keep the build warning-free.

- `@next/next/no-img-element` is **off** project-wide (`.eslintrc.json`). The app
  is a static export with `images: { unoptimized: true }` served by the local
  sidecar, and the `<img>` sites are user/attachment images (markdown
  URLs, `data:`/`blob:` previews, arbitrary dimensions) plus the local app icon.
  `next/image` would add required width/height constraints (or `fill` wrappers)
  without any optimization benefit in a local desktop app.
- `react-hooks/exhaustive-deps` stays **on**. Fix real dependency bugs; if an
  effect is intentionally run-once, use `// eslint-disable-next-line
  react-hooks/exhaustive-deps` with a one-line reason (see `MonacoEditor.tsx`).

## Routes

- `/` opens the chat workspace. `AppShell` owns the layout and keeps chat mounted while navigating.
- `/kb`, `/workflows`, `/scheduled`, `/tasks`, `/team`, and `/connectors` open their workspaces.
- `/settings/[group]` and `/settings/[group]/[sub]` open settings.
- `/pin` and `/delegated-view` are the entry routes for the corresponding desktop windows.

See the [architecture guide](../../docs/architecture.md) for the frontend structure and CI coverage.
