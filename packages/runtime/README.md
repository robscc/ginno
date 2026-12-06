# ginno-runtime

Python sidecar: FastAPI + LangGraph runtime for Ginno.

## Develop

```bash
uv sync
uv run uvicorn ginno_runtime.server:app --reload --port 8787
```

## Bundle

From the repository root, run `make runtime`. It builds the web export and packages it with the sidecar in PyInstaller's `onedir` mode. The bundle is staged in `packages/runtime/dist/ginno-runtime/`.

## Layout

```
src/ginno_runtime/
├── paths.py            # ~/.ginno path resolution
├── state.py            # AgentState TypedDict
├── checkpointer.py     # FileCheckpointer backed by append-only JSONL
├── graph.py            # LangGraph assembly, see the topology in the architecture guide
├── server.py           # FastAPI app shell + router wiring (+ compat facade)
├── server_shared.py    # process-wide mutable state + WS event push helpers
├── session_meta.py     # per-project session index helpers
├── api/                # Domain routers, turn execution and WebSocket handlers
├── code_mode/          # Code Mode execution and recovery
├── __main__.py         # PyInstaller entry
├── skills/loader.py    # SKILL.md loader
├── mcp/registry.py    # MCP server registry + tool bridge
├── hooks/dispatcher.py # hook event dispatcher
├── permission/policy.py# allow/deny/ask matcher
└── tools/builtin.py    # Read/Grep/Glob/Write/Edit/Bash
```

## Runtime layout on disk

See the [architecture guide](../../docs/architecture.md) for process topology, development commands, and the runtime data layout under `~/.ginno/`.
