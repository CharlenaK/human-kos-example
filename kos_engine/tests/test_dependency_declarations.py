"""Declared dependency floors must stay consistent with `uv.lock` (BUG-03 / IMPR-06)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    parts = []
    for segment in version.split("."):
        digits = re.match(r"^(\d+)", segment)
        if not digits:
            break
        parts.append(int(digits.group(1)))
    return tuple(parts)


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


def test_all_declared_dependencies_align_with_uv_lock() -> None:
    """Every runtime and dev dependency floor in `pyproject.toml` must match `uv.lock` metadata
    and be <= every resolved version in `uv.lock` (IMPR-06).
    """
    pyproject = tomllib.loads((ENGINE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock_data = tomllib.loads((ENGINE_ROOT / "uv.lock").read_text(encoding="utf-8"))

    resolved_versions: dict[str, list[str]] = {}
    kos_meta_specifiers: dict[str, str] = {}
    for pkg in lock_data.get("package", []):
        name = pkg["name"].lower()
        if "version" in pkg:
            resolved_versions.setdefault(name, []).append(pkg["version"])
        if name == "kos-engine":
            for req in pkg.get("metadata", {}).get("requires-dist", []):
                kos_meta_specifiers[req["name"].lower()] = req.get("specifier", "")

    all_declared = list(pyproject["project"]["dependencies"]) + list(
        pyproject["project"].get("optional-dependencies", {}).get("dev", [])
    )
    for req_str in all_declared:
        m = re.fullmatch(r"([a-zA-Z0-9_.-]+)>=([0-9][0-9.]*)", req_str.strip())
        assert m, f"Expected explicit >= floor in pyproject.toml, got: {req_str}"
        pkg_name = m.group(1).lower()
        floor_ver = m.group(2)

        assert pkg_name in resolved_versions, f"{pkg_name} missing from uv.lock"
        assert kos_meta_specifiers.get(pkg_name) == f">={floor_ver}", (
            f"uv.lock metadata specifier mismatch for {pkg_name}: "
            f"expected >={floor_ver}, got {kos_meta_specifiers.get(pkg_name)!r}"
        )
        for locked_ver in resolved_versions[pkg_name]:
            assert _parse_version_tuple(locked_ver) >= _parse_version_tuple(floor_ver), (
                f"{pkg_name}: uv.lock resolved {locked_ver} < declared floor {floor_ver}"
            )

