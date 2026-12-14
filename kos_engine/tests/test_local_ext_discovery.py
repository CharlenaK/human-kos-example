"""Extension packs are discovered from the directory, not from a list in the engine."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kos_engine.core.workspace import KosLicenseBoundaryError, KosWorkspace


def _make_core(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE kos_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        INSERT INTO kos_meta VALUES ("schema_version", "1.0.0", "2026-01-01");
        CREATE TABLE kos_provenance (
            source_id TEXT PRIMARY KEY, source_name TEXT, version TEXT,
            license_spdx TEXT, dist_tier TEXT, attribution_text TEXT,
            homepage_url TEXT, fetched_at TEXT, notes TEXT
        );
        INSERT INTO kos_provenance VALUES (
            "CORE_SRC", "Core Source", "1.0", "CC0-1.0", "dist_core", "core", NULL, "2026-01-01", NULL
        );
        CREATE TABLE kos_nodes (node_id TEXT PRIMARY KEY);
        """
    )
    con.commit()
    con.close()


def _make_pack(
    path: Path,
    *,
    local_only: bool = False,
    label_zh: str | None = None,
    label_en: str | None = None,
    kos_like: bool = True,
) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE kos_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        INSERT INTO kos_meta VALUES ("schema_version", "1.0.0", "2026-01-01");
        CREATE TABLE kos_provenance (
            source_id TEXT PRIMARY KEY, source_name TEXT, version TEXT,
            license_spdx TEXT, dist_tier TEXT, attribution_text TEXT,
            homepage_url TEXT, fetched_at TEXT, notes TEXT
        );
        CREATE TABLE kos_nodes (
            node_id TEXT PRIMARY KEY, min_zoom_tier INTEGER, info_content REAL
        );
        CREATE TABLE kos_edges (
            source_id TEXT, target_id TEXT, relation_type TEXT, weight REAL,
            polarity REAL, provenance_source_id TEXT, evidence_json TEXT
        );
        """
    )
    if not kos_like:
        con.execute("DROP TABLE kos_nodes")
        con.commit()
        con.close()
        return
    tier = "local_only" if local_only else "dist_core"
    con.execute(
        "INSERT INTO kos_provenance VALUES (?,?,?,?,?,?,?,?,?)",
        ("PK_SRC", "Pack Source", "1.0", "CC0-1.0", tier, "pack", None, "2026-01-01", None),
    )
    con.executemany(
        "INSERT INTO kos_nodes(node_id, min_zoom_tier, info_content) VALUES (?,?,?)",
        [("n1", 3, 1.0), ("n2", 3, 1.0)],
    )
    for key, value in (("pack_label_zh", label_zh), ("pack_label_en", label_en)):
        if value is not None:
            con.execute("INSERT INTO kos_meta VALUES (?,?,?)", (key, value, "2026-01-01"))
    con.commit()
    con.close()


@pytest.fixture()
def ext_dir(tmp_path: Path) -> Path:
    _make_core(tmp_path / "human_kos_core.sqlite")
    packs = tmp_path / "ext"
    packs.mkdir()
    # A locally built pack nobody ever added to a source-code list, labelled by itself.
    _make_pack(packs / "alpha_local.sqlite", local_only=True, label_zh="局部词表", label_en="LOCAL")
    # A pack that is mountable but says nothing about itself: shown by its id.
    _make_pack(packs / "beta.sqlite")
    # A file that is not a KOS pack, and one that would shadow the core: both skipped.
    _make_pack(packs / "garbage.sqlite", kos_like=False)
    _make_pack(packs / "core.sqlite")
    return tmp_path


def test_directory_drives_discovery_not_a_name_list(ext_dir: Path) -> None:
    ws = KosWorkspace.open_workspace(ext_dir / "human_kos_core.sqlite", ext_dir / "ext")
    try:
        assert ws.list_available_extensions() == ["alpha_local", "beta"]
        labels = ws.get_pack_labels()
        # A pack names itself through kos_meta; the engine keeps no table of local names.
        assert labels["alpha_local"] == "【局部词表（LOCAL）】"
        assert labels["beta"] == "beta"
    finally:
        ws.close()


def test_local_pack_attaches_and_keeps_the_local_only_gate(ext_dir: Path) -> None:
    core = ext_dir / "human_kos_core.sqlite"
    with KosWorkspace.open_workspace(core, ext_dir / "ext", allow_local_only=False) as guarded:
        with pytest.raises(KosLicenseBoundaryError):
            guarded.attach_extension("alpha_local")

    with KosWorkspace.open_workspace(core, ext_dir / "ext", allow_local_only=True) as ws:
        info = ws.attach_extension("alpha_local")
        assert info.local_only is True
        assert info.display_name == "【局部词表（LOCAL）】"
        assert info.node_count == 2
        assert "alpha_local" in ws.active_packages
        ws.detach_extension("alpha_local")
        assert "alpha_local" not in ws.active_packages


def test_pack_ids_are_file_names_never_paths(ext_dir: Path) -> None:
    with KosWorkspace.open_workspace(
        ext_dir / "human_kos_core.sqlite", ext_dir / "ext", allow_local_only=True
    ) as ws:
        for bad in ("../human_kos_core", "..\\x", "a/b", "", "core", "x" * 70):
            with pytest.raises(ValueError):
                ws.attach_extension(bad)
        with pytest.raises(FileNotFoundError):
            ws.attach_extension("never_built")

def test_local_only_dir_beside_the_core_is_a_second_extension_root(tmp_path: Path) -> None:
    """`human_kos_ext` and `local_only_ext` are both mountable on the same map."""
    _make_core(tmp_path / "human_kos_core.sqlite")
    ext = tmp_path / "human_kos_ext"
    local = tmp_path / "local_only_ext"
    ext.mkdir()
    local.mkdir()
    _make_pack(ext / "beta.sqlite")
    _make_pack(local / "alpha_local.sqlite", local_only=True, label_zh="局部词表", label_en="LOCAL")
    with KosWorkspace.open_workspace(tmp_path / "human_kos_core.sqlite", ext, allow_local_only=True) as ws:
        assert ws.ext_dirs == [ext.resolve(), local.resolve()]
        assert ws.list_available_extensions() == ["beta", "alpha_local"]
        assert ws.get_pack_labels()["alpha_local"] == "【局部词表（LOCAL）】"
        assert ws.attach_extension("alpha_local").local_only is True