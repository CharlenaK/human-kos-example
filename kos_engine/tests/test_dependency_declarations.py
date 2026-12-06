"""Declared dependency floors must match what the lock file actually resolves (BUG-03)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent


def test_mcp_dependency_floor_matches_the_lock_file() -> None:
    """`pyproject.toml` used to promise `mcp>=1.8.0` while `uv.lock` pinned 2.3.0.

    The engine imports `mcp.server.mcpserver.MCPServer`, which only exists in mcp 2.x, so a
    fresh install honouring the declared floor got the 1.x fallback (or an ImportError)
    that the lock-built virtualenv could never reveal. The floor and the lock therefore
    have to name the same version.
    """
    pyproject = tomllib.loads((ENGINE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = [d for d in pyproject["project"]["dependencies"] if d.lower().startswith("mcp")]
    assert len(declared) == 1, declared

    match = re.fullmatch(r"mcp>=([0-9][0-9.]*)", declared[0])
    assert match, f"unexpected mcp requirement: {declared[0]}"

    lock = (ENGINE_ROOT / "uv.lock").read_text(encoding="utf-8")
    locked = re.search(r'^name = "mcp"\nversion = "([^"]+)"', lock, re.MULTILINE)
    assert locked, "uv.lock has no mcp package entry"
    assert match.group(1) == locked.group(1), (
        f"pyproject declares mcp>={match.group(1)} but uv.lock resolves {locked.group(1)}"
    )
