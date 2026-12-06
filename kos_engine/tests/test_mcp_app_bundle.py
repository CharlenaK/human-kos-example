"""MCP App bundle contract: the hosted map must complete the MCP Apps handshake (BUG-01)."""

from __future__ import annotations

from pathlib import Path

from kos_engine.api.mcp_server import MCP_APP_MAX_BYTES, load_mcp_app_html

STATIC_MAP = Path(__file__).resolve().parent.parent / "src" / "kos_engine" / "static" / "map"


def test_map_bundle_answers_the_mcp_apps_initialize_handshake() -> None:
    """A host that never sees `ui/initialize` prints "App did not initialize" after 30 s.

    That is exactly what happened: the map rendered and fetched data, while Open WebUI
    (`MCPApp.svelte`) sat on its 30 s timer, then printed the line and tore the bridge
    down. The app has to speak the guest side of SEP-1865, so the shipped bundle must
    contain the initialize/initialized pair, the two host notifications it consumes, and
    the teardown answer. Offsets are also checked against the 5 MB MCP App limit.
    """
    html = load_mcp_app_html(static_map_dir=STATIC_MAP, api_origin="http://127.0.0.1:8787")

    assert "<!doctype html>" in html.lower()
    for method in (
        "ui/initialize",
        "ui/notifications/initialized",
        "ui/notifications/tool-input",
        "ui/notifications/tool-result",
        "ui/resource-teardown",
    ):
        assert method in html, f"the bundle never speaks {method}"

    assert len(html.encode("utf-8")) < MCP_APP_MAX_BYTES
