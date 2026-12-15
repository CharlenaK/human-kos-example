# kos-engine

Independent Python 3.11+ L2 Adapter Contract v1.0 engine, L3 `personal_bridge.sqlite` (DB III) manager, FastAPI HTTP/Viewport API, FastMCP Server (with MCP Apps), and WebGL 2D Knowledge World Map host for **Human KOS Database II (L1)**.

## Core Invariants

1. **Read-Only L1 (DB II)**: Opens `human_kos_core.sqlite` and `human_kos_ext/*.sqlite` strictly via `mode=ro` + `PRAGMA query_only = ON`. Never mutates DB II.
2. **Three-Database Isolation**: DB I (client sessions, read-only import), DB II (read-only KOS standard base), DB III (`personal_bridge.sqlite`, independent local writable ledger).
3. **Lightweight Vector Inference**: Uses `onnxruntime` + `tokenizers` + `numpy` for `intfloat/multilingual-e5-small` (`"query: "` prefix, int8 dequantization, per-facet z-score + RRF), with automatic FTS5 fallback when no ONNX model directory is provided.
4. **Client-Agnostic**: Zero coupling to any client fork; exposes Python SDK, Local HTTP/Viewport API, and MCP Server (stdio + Streamable HTTP + MCP Apps).

## Quick Start

```powershell
cd kos_engine
uv sync --extra dev
uv run pytest -v
# verified one-command L1 fetch (core + extension packs, SHA-256 checked)
uv run kos-engine fetch-l1 --dest ../my-kos-data
uv run kos-engine serve --core ../kos_build/release/human_kos_core.sqlite --port 8787
```

## Single Instance &amp; Shared L1 Binding

`serve` and `mcp` are two long-lived roles of **one** `kos-engine` instance. A terminal session (one OS user) may have at most one of each role at a time; the second role joins the first's L1 binding no matter which command starts first. Both roles must start from the same checkout: the machine-wide role locks are shared, but the binding record is workspace-local, so a role from another checkout is refused instead of borrowing a different workspace's core database.

- The first role resolves its binding with the usual precedence: explicit CLI flag > environment variable > `.kos_local/engine_settings.json` > repository default. That binding includes `core_path`, `ext_dir`, `model_dir`, `bridge_db_path` and `allow_local_only`.
- The joining role inherits those values. If it explicitly passes a different `--core` / `--ext-dir` / `--model-dir` / `--bridge-db`, it exits with a conflict instead of silently opening another L1 database. `serve` and `mcp` therefore always read the same `human_kos_core.sqlite` while they are one instance.
- Starting a second `serve` (even with a different `--host`/`--port`) or a second `mcp` is refused. The role lock makes this hold across different checkouts on the same machine, not only inside one repository.
- A `/map` runtime rebind publishes a new binding revision; the running MCP role reopens its workspace on that revision without a restart.
- The live binding record and workspace-local locks live under `.kos_local/runtime`. Machine-wide role/startup locks are Windows named mutexes (session scope) and POSIX file locks in `$XDG_RUNTIME_DIR/human-kos` or `~/.cache/human-kos/runtime`; they make a second `serve`/`mcp` fail even from another checkout. The record is per workspace, so start `serve` and `mcp` from the same checkout.

If an older pre-lock `serve`/`mcp` process is still running after upgrading, stop it once; it cannot hold the new role lock and would otherwise coexist.

```bash
# window 1: the serve role establishes the binding
uv run kos-engine --core ../my-kos-data/human_kos_core.sqlite serve --port 8787
# window 2: the mcp role joins it; omitting --core is intentional
uv run kos-engine mcp --transport streamable-http --port 8788
```
