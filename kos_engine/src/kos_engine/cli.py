"""CLI entrypoint for `kos-engine` (HTTP/Viewport server, MCP server, importers, and probe)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional, Sequence

from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.bridge.importers.cherry_studio import import_cherry_studio_backup
from kos_engine.bridge.importers.open_webui import import_open_webui_export
from kos_engine.config import EngineConfig
from kos_engine.core.workspace import KosWorkspace
from kos_engine.runtime_instance import (
    ExplicitSelection,
    InstanceBinding,
    InstanceLease,
    InstanceSnapshot,
    RefreshingWorkspace,
    RuntimeInstance,
    RuntimeInstanceError,
)


def _transport_security(args: argparse.Namespace):
    """Build FastMCP transport-security settings for `--transport streamable-http`.

    Returns ``None`` to keep the SDK default (loopback-only Host allowlist) when the
    caller did not ask for anything. Docker Desktop users forward traffic with the
    ``host.docker.internal`` Host header, which the default allowlist rejects with
    HTTP 421, so ``--allow-host host.docker.internal:8788`` is the supported knob.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    if args.no_dns_rebinding_protection:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    extra_hosts = [h.strip() for h in (getattr(args, "allow_host", None) or []) if h and h.strip()]
    if not extra_hosts:
        return None

    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for host in extra_hosts:
        allowed_hosts.append(host)
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:]+\]|[^:\[\]]+):\d{1,5}", host):
            allowed_hosts.append(f"{host}:*")
        allowed_origins.append(f"http://{host}")
        allowed_origins.append(f"https://{host}")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(set(allowed_hosts)),
        allowed_origins=sorted(set(allowed_origins)),
    )


def _runtime_binding(cfg: EngineConfig) -> InstanceBinding:
    return InstanceBinding(
        core_path=cfg.core_path,
        ext_dir=cfg.ext_dir,
        model_dir=cfg.model_dir,
        bridge_db_path=cfg.bridge_db_path,
        allow_local_only=cfg.allow_local_only,
    )


def _explicit_selection(args: argparse.Namespace) -> ExplicitSelection:
    """Record only values the caller intentionally chose (CLI flag or environment)."""
    return ExplicitSelection(
        core_path=bool(args.core or os.environ.get("KOS_CORE_DB")),
        ext_dir=bool(args.ext_dir or os.environ.get("KOS_EXT_DIR")),
        model_dir=bool(args.model_dir or os.environ.get("KOS_E5_MODEL_DIR")),
        bridge_db_path=bool(args.bridge_db or os.environ.get("KOS_BRIDGE_DB")),
        allow_local_only=bool(args.allow_local_only),
    )


def _apply_binding(cfg: EngineConfig, binding: InstanceBinding) -> EngineConfig:
    return replace(
        cfg,
        core_path=binding.core_path,
        ext_dir=binding.ext_dir,
        model_dir=binding.model_dir,
        bridge_db_path=binding.bridge_db_path,
        allow_local_only=binding.allow_local_only,
    )


def _role_metadata(args: argparse.Namespace, cfg: EngineConfig) -> dict:
    if args.command == "serve":
        return {"host": cfg.host, "port": cfg.port}
    return {
        "transport": args.transport,
        "host": args.host if args.transport == "streamable-http" else None,
        "port": args.port if args.transport == "streamable-http" else None,
        "api_origin": args.api_origin,
    }


def _join_instance(args: argparse.Namespace, cfg: EngineConfig) -> tuple[InstanceLease, InstanceSnapshot]:
    runtime_root = cfg.settings_path.parent / "runtime" if cfg.settings_path is not None else None
    runtime = RuntimeInstance(runtime_root=runtime_root)
    lease, snapshot = runtime.join(
        args.command,
        _runtime_binding(cfg),
        _explicit_selection(args),
        metadata=_role_metadata(args, cfg),
    )
    return lease, snapshot


def _print_runtime_status(lease: InstanceLease, snapshot: InstanceSnapshot) -> None:
    binding = snapshot.binding
    state = "joined existing" if lease.joined else "created"
    print(
        f"[kos-engine] instance={lease.instance_id} role={lease.role} {state} "
        f"binding core={binding.core_path} ext={binding.ext_dir or '-'} "
        f"allow_local_only={binding.allow_local_only}",
        file=sys.stderr,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kos-engine", description="Human KOS L2/L3 Standalone Engine CLI")
    parser.add_argument("--core", type=str, default=None, help="Path to L1 human_kos_core.sqlite")
    parser.add_argument("--ext-dir", type=str, default=None, help="Path to L1 human_kos_ext directory")
    parser.add_argument("--model-dir", type=str, default=None, help="Path to ONNX multilingual-e5-small directory")
    parser.add_argument("--bridge-db", type=str, default=None, help="Path to writable DB III personal_bridge.sqlite")
    parser.add_argument("--allow-local-only", action="store_true", help="Explicitly allow local_only L1 sources")

    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run local FastAPI HTTP/Viewport API + hosted 2D Knowledge World Map")
    p_serve.add_argument("--host", type=str, default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8787)

    p_mcp = sub.add_parser("mcp", help="Run FastMCP Server (stdio or streamable-http)")
    p_mcp.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    p_mcp.add_argument("--api-origin", type=str, default="http://127.0.0.1:8787")
    p_mcp.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind address for --transport streamable-http (default: 127.0.0.1; use 0.0.0.0 to accept LAN/Docker traffic)",
    )
    p_mcp.add_argument(
        "--port",
        type=int,
        default=8788,
        help="TCP port for --transport streamable-http (default: 8788, matching mcp_server_config.json)",
    )
    p_mcp.add_argument(
        "--allow-host",
        action="append",
        default=None,
        metavar="HOST[:PORT]",
        help=(
            "Extra Host header value accepted by the streamable-http server, repeatable. "
            "Docker Desktop users normally need: --allow-host host.docker.internal:8788"
        ),
    )
    p_mcp.add_argument(
        "--no-dns-rebinding-protection",
        action="store_true",
        help="Disable the Host-header allowlist entirely (only for trusted local/LAN setups)",
    )

    p_cherry = sub.add_parser(
        "import-cherry",
        help="Import an explicitly specified Cherry Studio SQLite/JSON backup into DB III (dry-run by default)",
    )
    p_cherry.add_argument("--backup", required=True, type=str, help="Explicit backup file path (.sqlite/.db/.json)")
    p_cherry.add_argument("--commit", action="store_true", help="Actually write to DB III (default is dry-run)")
    p_cherry.add_argument("--no-secret-filter", action="store_true", help="Disable secret/key regex filtering")

    p_owui = sub.add_parser("import-owui", help="Import an Open WebUI JSON export into DB III (dry-run by default)")
    p_owui.add_argument("--export", required=True, type=str, help="Path to Open WebUI JSON export file")
    p_owui.add_argument("--commit", action="store_true", help="Actually write to DB III (default is dry-run)")

    p_fetch = sub.add_parser(
        "fetch-l1",
        help="Download and SHA-256 verify the public L1 atlas (core + extension packs)",
    )
    p_fetch.add_argument(
        "--dest",
        type=str,
        default="human_kos_data",
        help="Destination directory; the core and human_kos_ext/ layout are created there",
    )
    p_fetch.add_argument("--repo", type=str, default="CharlenaK/human-kos", help="GitHub repo hosting the release")
    p_fetch.add_argument("--tag", type=str, default="v1.0.0", help="Release tag to fetch")
    p_fetch.add_argument(
        "--packs",
        type=str,
        default="all",
        help="'all', 'core', or a comma-separated pack id list (e.g. unesco,lcsh)",
    )
    p_fetch.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify files already on disk against MANIFEST.json; never download",
    )
    p_fetch.add_argument("--force", action="store_true", help="Re-download even when a verified file exists")

    sub.add_parser("probe", help="Run quick L1 read-only + DB III health probe")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "fetch-l1":
        from kos_engine.l1_fetch import L1FetchError, fetch_l1

        try:
            report = fetch_l1(
                Path(args.dest),
                repo=args.repo,
                tag=args.tag,
                packs=args.packs,
                verify_only=args.verify_only,
                force=args.force,
                log=lambda message: print(message, file=sys.stderr),
            )
        except L1FetchError as exc:
            print(f"[fetch-l1] {exc}", file=sys.stderr)
            return 1
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.ok else 1

    cfg = EngineConfig.from_env(
        core_path=args.core,
        ext_dir=args.ext_dir,
        model_dir=args.model_dir,
        bridge_db_path=args.bridge_db,
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        allow_local_only=args.allow_local_only,
    )

    lease: Optional[InstanceLease] = None
    if args.command in {"serve", "mcp"}:
        try:
            lease, snapshot = _join_instance(args, cfg)
        except RuntimeInstanceError as exc:
            print(f"[kos-engine] {exc}", file=sys.stderr)
            return 1
        cfg = _apply_binding(cfg, snapshot.binding)
        _print_runtime_status(lease, snapshot)

    if args.command == "serve":
        import uvicorn

        from kos_engine.api.http_app import create_app

        if lease is None:  # pragma: no cover - defensive; join above always succeeds here
            return 1
        workspace = None
        bridge = None
        try:
            workspace = KosWorkspace.open_workspace(
                cfg.core_path, cfg.ext_dir, model_dir=cfg.model_dir, allow_local_only=cfg.allow_local_only
            )
            bridge = PersonalBridgeDB(cfg.bridge_db_path)
            app = create_app(
                workspace,
                bridge,
                static_map_dir=cfg.static_map_dir,
                settings_path=cfg.settings_path,
                on_rebind=lease.update_binding,
            )
            uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
        finally:
            if bridge is not None:
                bridge.close()
            if workspace is not None:
                workspace.close()
            lease.close()
        return 0

    if args.command == "mcp":
        from kos_engine.api.mcp_server import create_mcp_server

        if lease is None:  # pragma: no cover - defensive; join above always succeeds here
            return 1
        workspace = None
        bridge = None
        try:
            workspace = RefreshingWorkspace(lease)
            bridge = PersonalBridgeDB(cfg.bridge_db_path)
            mcp = create_mcp_server(
                workspace, bridge, api_origin=args.api_origin, static_map_dir=cfg.static_map_dir
            )
            run_kwargs: dict = {}
            if args.transport == "streamable-http":
                run_kwargs["host"] = args.host
                run_kwargs["port"] = args.port
                transport_security = _transport_security(args)
                if transport_security is not None:
                    run_kwargs["transport_security"] = transport_security
            mcp.run(transport=args.transport, **run_kwargs)
        finally:
            if bridge is not None:
                bridge.close()
            if workspace is not None:
                workspace.close()
            lease.close()
        return 0

    if args.command == "import-cherry":
        with PersonalBridgeDB(cfg.bridge_db_path) as bridge:
            res = import_cherry_studio_backup(
                bridge,
                backup_path=Path(args.backup),
                dry_run=not args.commit,
                filter_secrets=not args.no_secret_filter,
            )
            print(res.model_dump_json(indent=2))
        return 0

    if args.command == "import-owui":
        with PersonalBridgeDB(cfg.bridge_db_path) as bridge:
            res = import_open_webui_export(
                bridge,
                payload_or_path=Path(args.export),
                dry_run=not args.commit,
            )
            print(res.model_dump_json(indent=2))
        return 0

    if args.command == "probe":
        with KosWorkspace.open_workspace(
            cfg.core_path, cfg.ext_dir, model_dir=cfg.model_dir, allow_local_only=cfg.allow_local_only
        ) as ws, PersonalBridgeDB(cfg.bridge_db_path) as bridge:
            meta = ws.get_meta()
            vp = ws.query_viewport((0, 0, 10000, 10000), zoom_tier=0, limit=50)
            out = {
                "ok": True,
                "schema_version": meta.schema_version,
                "core_nodes": meta.core_node_count,
                "available_extensions": ws.list_available_extensions(),
                "encoder_available": ws.encoder.available,
                "viewport_tier0_nodes": vp.total_returned,
                "bridge_stats": bridge.get_stats(),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
