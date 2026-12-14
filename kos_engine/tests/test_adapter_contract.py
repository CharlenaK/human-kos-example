"""Adapter Contract v1.0 Conformance Tests for kos-engine (P3-A1 & P3-A2)."""

from __future__ import annotations

import os
import sqlite3
import statistics
import time
from pathlib import Path

import pytest

from kos_engine.core.models import ALL_FACETS
from kos_engine.core.workspace import (
    KosLicenseBoundaryError,
    KosSchemaVersionError,
    KosWorkspace,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_l1_core() -> Path:
    env_p = os.environ.get("KOS_CORE_DB")
    if env_p:
        return Path(env_p).resolve()
    for base in (REPO_ROOT, REPO_ROOT.parent):
        for rel in ("kos_build/release/human_kos_core.sqlite", "data/human_kos_core.sqlite"):
            cand = base / rel
            if cand.is_file():
                return cand
    return REPO_ROOT / "data" / "human_kos_core.sqlite"


L1_CORE = _resolve_l1_core()
L1_EXT_DIR = Path(os.environ.get("KOS_EXT_DIR") or (L1_CORE.parent / "human_kos_ext"))
E5_MODEL_DIR = Path(
    os.environ.get("KOS_E5_MODEL_DIR")
    or (REPO_ROOT.parent / "Data Repository" / "_derived" / "models" / "multilingual-e5-small")
)


@pytest.fixture(scope="module")
def workspace() -> KosWorkspace:
    ws = KosWorkspace.open_workspace(
        core_path=L1_CORE,
        ext_dir=L1_EXT_DIR,
        model_dir=E5_MODEL_DIR if E5_MODEL_DIR.is_dir() else None,
        verify_sha256=True,
    )
    yield ws
    ws.close()


def test_readonly_hard_constraint(workspace: KosWorkspace) -> None:
    """P3-A1: DB II must be strictly read-only (mode=ro + PRAGMA query_only=ON)."""
    with pytest.raises(sqlite3.OperationalError):
        workspace._con.execute("CREATE TABLE should_fail (id INT)")
    with pytest.raises(sqlite3.OperationalError):
        workspace._con.execute("DELETE FROM kos_meta WHERE key = 'schema_version'")


def test_meta_handshake_and_sha256(workspace: KosWorkspace) -> None:
    """Contract §1.1(6): kos_meta handshake + MANIFEST SHA-256 verification."""
    meta = workspace.get_meta()
    assert meta.schema_version == "1.0.0"
    assert meta.embedding_version == "e5-small-int8-v1"
    assert meta.layout_version == "umap-n15-d01-cos-s42-v1"
    assert meta.embedding_dim == 384
    assert meta.embedding_quant == "int8"
    assert meta.core_node_count > 80_000
    assert meta.sha256_verified is True


def test_meta_mounted_node_count_follows_the_mount_set(workspace: KosWorkspace) -> None:
    """`core_node_count` is one file's count; the map badge needs the mounted total.

    Reporting 84,552 after ten packs are mounted reads as "nothing is loaded". The
    handshake keeps `core_node_count` (core-only contract) and adds `mounted_node_count`
    = core + attached standard packs, recomputed on every attach/detach.
    """
    core = workspace.get_meta().core_node_count
    assert workspace.get_meta().mounted_node_count == core

    available = set(workspace.list_available_extensions())
    pack_id = next((p for p in ("iscedf", "edam", "compendium") if p in available), None)
    if pack_id is None:
        pytest.skip("no small extension pack available to mount")

    info = workspace.attach_extension(pack_id)
    try:
        meta = workspace.get_meta()
        assert pack_id in meta.active_packages
        assert meta.mounted_node_count == core + info.node_count
        assert meta.mounted_node_count > meta.core_node_count
    finally:
        workspace.detach_extension(pack_id)
    assert workspace.get_meta().mounted_node_count == core


def test_extension_labels_name_every_pack_for_a_reader() -> None:
    """Pack ids are storage keys; every reader-facing surface shows 【中文全称（英文缩写）】.

    `aat` or `cn_rel` means nothing to someone who does not already know the vocabulary
    behind it, so the on-demand mount bar, the ShareAlike notice and the toasts all render
    the label table instead. A pack without an entry falls back to its bare id, which is
    visible rather than a plausible-looking wrong name.
    """
    from kos_engine.core.pack_labels import PACK_DISPLAY_NAMES, pack_display_name

    # The table names the packs this release ships. It is a convenience, not a gate:
    # `test_local_ext_discovery` proves an unknown id is still discovered and mounted,
    # and named by the pack itself.
    for pack_id, (zh, abbr) in PACK_DISPLAY_NAMES.items():
        assert zh and abbr
        label = pack_display_name(pack_id)
        assert label == f"【{zh}（{abbr}）】"
        # The storage key itself must not leak into what a reader sees. `core` is the one
        # exception: its label legitimately ends in the abbreviation "core".
        if pack_id != "core":
            assert pack_id not in label
    assert pack_display_name("no_such_pack") == "no_such_pack"


def test_schema_version_incompatibility_rejected(tmp_path: Path) -> None:
    bad_db = tmp_path / "bad_v2.sqlite"
    con = sqlite3.connect(bad_db)
    con.execute("CREATE TABLE kos_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    con.execute("INSERT INTO kos_meta VALUES ('schema_version', '2.0.0', '2026-01-01')")
    con.commit()
    con.close()

    with pytest.raises(KosSchemaVersionError):
        KosWorkspace.open_workspace(bad_db)


def test_local_only_guard(tmp_path: Path) -> None:
    local_db = tmp_path / "local_only.sqlite"
    con = sqlite3.connect(local_db)
    con.executescript(
        """
        CREATE TABLE kos_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        INSERT INTO kos_meta VALUES ('schema_version', '1.0.0', '2026-01-01');
        CREATE TABLE kos_provenance (
            source_id TEXT PRIMARY KEY, source_name TEXT, version TEXT,
            license_spdx TEXT, dist_tier TEXT, attribution_text TEXT,
            homepage_url TEXT, fetched_at TEXT, notes TEXT
        );
        INSERT INTO kos_provenance VALUES (
            'LOCAL_SRC', 'Local Only Source', '1.0', 'NOASSERTION',
            'local_only', 'Local only notice', NULL, '2026-01-01', NULL
        );
        CREATE TABLE kos_nodes (node_id TEXT PRIMARY KEY);
        """
    )
    con.commit()
    con.close()

    with pytest.raises(KosLicenseBoundaryError):
        KosWorkspace.open_workspace(local_db, allow_local_only=False)

    with KosWorkspace.open_workspace(local_db, allow_local_only=True) as ws:
        report = ws.inspect_license_boundary(pack_ids=["core"])
        assert report.local_only_triggered is True


def test_on_demand_attach_detach_and_zero_vector_pack_fallback(workspace: KosWorkspace) -> None:
    """Contract §1.1(1) & (2): on-demand ATTACH/DETACH + zero-embedding pack graceful fallback."""
    info_lcsh = workspace.attach_extension("lcsh")
    assert info_lcsh.pack_id == "lcsh"
    assert info_lcsh.has_embeddings is False
    assert "lcsh" in workspace.active_packages

    # Hybrid query with zero-embedding lcsh pack must not fail
    cands = workspace.search_facet(
        "epistemology philosophy", "DOMAIN", mode="hybrid", top_k=10, ext_packs=["lcsh"]
    )
    assert len(cands) > 0
    assert all(c.facet_type == "DOMAIN" for c in cands)

    workspace.detach_extension("lcsh")
    assert "lcsh" not in workspace.active_packages


def test_facet_isolation_zero_mixing(workspace: KosWorkspace) -> None:
    """Contract §1.1(3) / A6: ambiguous words must stay strictly isolated per facet."""
    for term in ("test", "model", "agent"):
        by_facet = workspace.search_all_facets(term, mode="bm25", top_k=10)
        assert set(by_facet.keys()) == set(ALL_FACETS)
        for facet, cands in by_facet.items():
            assert all(c.facet_type == facet for c in cands), f"Cross-facet leak on {term}/{facet}"


def test_fts5_chinese_bm25_p95_under_20ms(workspace: KosWorkspace) -> None:
    """Contract §1.1(2) / A3: Chinese FTS5 BM25 P95 latency < 20 ms."""
    queries = [
        ("大语言模型与智能体系统", "PROCESS"),
        ("知识图谱构建与本体工程", "PROCESS"),
        ("认知心理学与哲学认识论", "DOMAIN"),
        ("青铜器与宋代瓷器美学", "ARTIFACT"),
        ("软件架构设计与项目管理", "ACTIVITY"),
        ("人工智能伦理与社会治理", "DOMAIN"),
        ("机器学习强化学习算法", "PROCESS"),
        ("建筑历史与文艺复兴雕塑", "ARTIFACT"),
        ("临床诊断与健康管理活动", "ACTIVITY"),
        ("批判性辩论与思想实验", "STANCE"),
    ]
    # Warm SQLite page cache once
    for q, f in queries[:2]:
        workspace.search_facet(q, f, mode="bm25", top_k=10)

    latencies_ms = []
    for _ in range(3):
        for q, f in queries:
            t0 = time.perf_counter()
            res = workspace.search_facet(q, f, mode="bm25", top_k=10)
            elapsed = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed)
            assert len(res) >= 0

    latencies_ms.sort()
    p95 = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
    budget_ms = float(os.environ.get("KOS_FTS5_P95_BUDGET_MS", "20.0"))
    assert p95 < budget_ms, f"FTS5 BM25 P95 too slow: {p95:.2f} ms (budget={budget_ms:.1f} ms, median={statistics.median(latencies_ms):.2f} ms)"


def test_onnx_e5_hybrid_zscore_and_fallback(workspace: KosWorkspace) -> None:
    """Contract §1.1(2): ONNX e5-small int8 dequantization + per-facet z-score + fallback."""
    if workspace.encoder.available:
        vec = workspace.encoder.encode_query("大语言模型推理优化")
        assert vec is not None
        assert vec.shape == (384,)
        cands = workspace.search_facet("大语言模型推理优化", "PROCESS", mode="hybrid", top_k=10, zscore_normalize=True)
        assert len(cands) > 0
        assert any(c.cosine_score is not None for c in cands)
        assert any(c.z_score is not None for c in cands)

    # Graceful FTS5 fallback when model_dir=None
    with KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None) as ws_no_vec:
        assert ws_no_vec.encoder.available is False
        fallback = ws_no_vec.search_facet("大语言模型", "PROCESS", mode="vector", top_k=5)
        assert len(fallback) > 0
        assert all("bm25_fallback" in c.matched_via for c in fallback)


def test_cn_rel_alias_bridge_and_share_alike_guard(workspace: KosWorkspace) -> None:
    """Contract §1.1(2) & (5): cn_rel zh->en alias bridge + ShareAlike provenance guard."""
    info = workspace.attach_extension("cn_rel")
    assert info.pack_kind == "cn_rel"
    assert info.share_alike is True

    cands = workspace.search_facet(
        "哲学认识论", "DOMAIN", mode="bm25", top_k=10, use_cn_alias_bridge=True
    )
    assert len(cands) > 0

    report = workspace.inspect_license_boundary(pack_ids=["core", "cn_rel"])
    assert report.share_alike_triggered is True
    assert report.local_only_triggered is False
    assert any("CC-BY-SA" in n for n in report.required_notices)

    workspace.detach_extension("cn_rel")


def test_aei_calibration_lookup(workspace: KosWorkspace) -> None:
    items = workspace.list_aei_calibration("onet_task", limit=5)
    assert len(items) == 5
    first = workspace.get_aei_calibration(items[0].axis_type, items[0].axis_key)
    assert first is not None
    assert first.total_pct > 90.0


def test_multi_hop_traversal_ic_root_and_unesco_bridge(workspace: KosWorkspace) -> None:
    """Contract §1.1(4): multi-hop traversal with IC>=1.5, exclude_roots, and unesco bridge."""
    seed_row = workspace._con.execute(
        """
        SELECT e.source_id
        FROM kos_edges e
        JOIN kos_nodes n ON n.node_id = e.source_id
        WHERE e.relation_type = 'oa:cooccur' AND n.info_content >= 1.5 AND n.is_root = 0
        LIMIT 1
        """
    ).fetchone()
    assert seed_row is not None
    seed_id = str(seed_row[0])

    subgraph = workspace.traverse_multi_hop(
        [seed_id],
        max_hops=2,
        relations=["oa:cooccur", "skos:broader", "skos:related", "skos:closeMatch"],
        include_negative=False,
        min_ic=1.5,
        exclude_roots=True,
        max_nodes=40,
    )
    assert len(subgraph.nodes) >= 2
    assert len(subgraph.edges) >= 1
    assert all(e.polarity == 1 for e in subgraph.edges)
    # Non-seed nodes must satisfy IC >= 1.5 and is_root == False
    for node in subgraph.nodes:
        if node.hop > 0:
            assert node.info_content >= 1.5
            assert node.is_root is False

    ancestry = workspace.get_ancestry(seed_id)
    assert len(ancestry) >= 1
    assert ancestry[-1].node_id == seed_id

    # Cross-pack unesco skos:related + SA provenance
    unesco_info = workspace.attach_extension("unesco")
    assert unesco_info.share_alike is True
    unesco_report = workspace.inspect_license_boundary(pack_ids=["unesco"])
    assert unesco_report.share_alike_triggered is True
    workspace.detach_extension("unesco")


def test_negative_edge_guard_explicit_opt_in(tmp_path: Path) -> None:
    """Contract §1.1(4): polarity=-1 edges excluded by default, returned only with include_negative=True."""
    db_path = tmp_path / "neg_edge_test.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE kos_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        INSERT INTO kos_meta VALUES ('schema_version', '1.0.0', '2026-01-01');
        CREATE TABLE kos_provenance (
            source_id TEXT PRIMARY KEY, source_name TEXT, version TEXT,
            license_spdx TEXT, dist_tier TEXT, attribution_text TEXT,
            homepage_url TEXT, fetched_at TEXT, notes TEXT
        );
        INSERT INTO kos_provenance VALUES ('TEST', 'Test', '1.0', 'CC0-1.0', 'dist_core', 'Test notice', NULL, '2026-01-01', NULL);
        CREATE TABLE kos_nodes (
            node_id TEXT PRIMARY KEY, spatial_id INTEGER, canonical_label_en TEXT, canonical_label_zh TEXT,
            label_zh_status TEXT, facet_type TEXT, source_id TEXT, source_code TEXT, wikidata_qid TEXT,
            parent_id TEXT, depth INTEGER, is_root INTEGER, breadcrumb_path TEXT, definition_summary TEXT,
            definition_status TEXT, info_content REAL, map_x REAL, map_y REAL, domain_partition_id TEXT,
            min_zoom_tier INTEGER, met_value REAL, geo_lat REAL, geo_lon REAL, extra_json TEXT
        );
        INSERT INTO kos_nodes VALUES
            ('n1', 1, 'Walking', '步行', 'native', 'ACTIVITY', 'TEST', '1', NULL, NULL, 1, 0, 'Act > Walking', NULL, 'missing', 3.0, 100, 100, 'p1', 1, NULL, NULL, NULL, NULL),
            ('n2', 2, 'Running', '跑步', 'native', 'ACTIVITY', 'TEST', '2', NULL, NULL, 1, 0, 'Act > Running', NULL, 'missing', 3.0, 120, 120, 'p1', 1, NULL, NULL, NULL, NULL),
            ('n3', 3, 'Wheelchair Exclusion', '轮椅排除项', 'native', 'ACTIVITY', 'TEST', '3', NULL, NULL, 1, 0, 'Act > Wheelchair', NULL, 'missing', 3.0, 140, 140, 'p1', 1, NULL, NULL, NULL, NULL);
        CREATE TABLE kos_edges (
            source_id TEXT, target_id TEXT, relation_type TEXT, weight REAL,
            polarity INTEGER, provenance_source_id TEXT, evidence_json TEXT
        );
        INSERT INTO kos_edges VALUES
            ('n1', 'n2', 'skos:related', 0.9, 1, 'TEST', NULL),
            ('n1', 'n3', 'icf:excludes', 1.0, -1, 'TEST', '{"note": "negative exclusion"}');
        """
    )
    con.commit()
    con.close()

    with KosWorkspace.open_workspace(db_path) as ws:
        sub_default = ws.traverse_multi_hop(["n1"], max_hops=1, include_negative=False, min_ic=1.5)
        assert {e.target_id for e in sub_default.edges} == {"n2"}

        sub_with_neg = ws.traverse_multi_hop(["n1"], max_hops=1, include_negative=True, min_ic=1.5)
        assert {e.target_id for e in sub_with_neg.edges} == {"n2", "n3"}
        neg_edges = [e for e in sub_with_neg.edges if e.polarity == -1]
        assert len(neg_edges) == 1
        assert neg_edges[0].relation_type == "icf:excludes"


def test_spatial_viewport_and_voronoi_partitions(workspace: KosWorkspace) -> None:
    """Contract §1.1(6): R*Tree 4-tier LoD viewport capped <= 5000 + Voronoi GeoJSON polygons."""
    vp0 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=0, limit=5000)
    assert 0 < vp0.total_returned <= 50
    assert all(n.min_zoom_tier == 0 for n in vp0.nodes)

    vp3 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=3, limit=99999)
    assert vp3.total_returned == 5000
    assert vp3.truncated is True

    parts = workspace.get_map_partitions()
    assert len(parts) > 5
    for p in parts[:5]:
        assert p.geometry.get("type") in ("Polygon", "MultiPolygon")
        assert len(p.geometry.get("coordinates", [])) > 0


def test_viewport_and_partitions_include_mounted_extension_packs(workspace: KosWorkspace) -> None:
    """FEAT-16: viewport + Voronoi layers union the core pack with mounted standard packs.

    Mounting an extension pack must add its 2D points, its intra-pack edges and its
    partition outlines to the shared UMAP space; detaching must remove them again.
    `pack_id` on every node/partition is the provenance handle callers rely on.
    """
    for pack_id in list(workspace.active_packages):
        if pack_id != "core":
            workspace.detach_extension(pack_id)

    core_vp = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=1, limit=2500)
    assert core_vp.total_returned > 0
    assert {n.pack_id for n in core_vp.nodes} == {"core"}
    assert {p.pack_id for p in workspace.get_map_partitions()} == {"core"}

    workspace.attach_extension("unesco")
    try:
        merged = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=1, limit=2500)
        assert {n.pack_id for n in merged.nodes} == {"core", "unesco"}
        assert merged.total_returned > core_vp.total_returned
        assert all(n.node_id.startswith("unesco:") for n in merged.nodes if n.pack_id == "unesco")

        bbox = (6500.0, 5600.0, 7000.0, 6000.0)
        inside = workspace.query_viewport(bbox, zoom_tier=3, limit=2500)
        assert inside.total_returned > 0
        assert all(bbox[0] <= n.map_x <= bbox[2] and bbox[1] <= n.map_y <= bbox[3] for n in inside.nodes)
        assert any(n.pack_id == "unesco" for n in inside.nodes)

        merged_parts = workspace.get_map_partitions()
        assert {p.pack_id for p in merged_parts} == {"core", "unesco"}
        for part in merged_parts:
            if part.pack_id == "unesco":
                assert part.partition_id.startswith("unesco")
                assert part.geometry.get("type") in ("Polygon", "MultiPolygon")
    finally:
        workspace.detach_extension("unesco")

    restored = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=1, limit=2500)
    assert {n.pack_id for n in restored.nodes} == {"core"}
    assert {p.pack_id for p in workspace.get_map_partitions()} == {"core"}


def test_viewport_dedupes_node_ids_shared_with_core(workspace: KosWorkspace) -> None:
    """BUG-05: a pack may re-ship core bridge nodes; the merged viewport must not repeat ids.

    Node ids are the client graph key, so one duplicated id aborts `Graph.addNode` and the
    whole viewport render is dropped. `compendium` shares 22 `comp:*` anchors with core.
    """
    ext_dir = workspace.ext_dir
    if ext_dir is None or not (Path(ext_dir) / "compendium.sqlite").is_file():
        pytest.skip("compendium extension pack not available")

    row = workspace._con.execute(
        "SELECT map_x, map_y FROM kos_nodes WHERE node_id = 'comp:H_14'"
    ).fetchone()
    assert row is not None
    mx, my = float(row[0]), float(row[1])

    workspace.attach_extension("compendium")
    try:
        vp = workspace.query_viewport((mx - 200, my - 200, mx + 200, my + 200), zoom_tier=3, limit=5000)
        ids = [n.node_id for n in vp.nodes]
        assert ids, "the overlap anchor must be visible in its own bbox"
        assert len(ids) == len(set(ids)), "merged viewport must not repeat node ids"
        assert ids.count("comp:H_14") == 1
        # Core owns the shared id, so the overlap resolves to the core provenance layer.
        anchor = next(n for n in vp.nodes if n.node_id == "comp:H_14")
        assert anchor.pack_id == "core"
        assert any(n.pack_id == "compendium" for n in vp.nodes)
    finally:
        workspace.detach_extension("compendium")


def test_lod_tier_budget_keeps_deep_tiers_and_packs_visible(workspace: KosWorkspace) -> None:
    """Deep LoD tiers keep a share of the viewport budget (T3 must actually show tier-3 nodes).

    Shallow-first ordering spent the whole budget on core T0-T2 (3,336 nodes), so the T3
    control and every mounted pack whose nodes are tier 3 (lcsh, dila, periodo,
    compendium) were invisible at the full-map zoom.
    """
    for pack_id in list(workspace.active_packages):
        if pack_id != "core":
            workspace.detach_extension(pack_id)

    vp3 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=3, limit=2500)
    tiers = {n.min_zoom_tier for n in vp3.nodes}
    assert tiers == {0, 1, 2, 3}, f"expected every LoD tier to be represented, got {tiers}"
    deep = [n for n in vp3.nodes if n.min_zoom_tier == 3]
    assert len(deep) > 100, "tier 3 must receive a real share of the budget"

    vp1 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=1, limit=2500)
    assert {n.min_zoom_tier for n in vp1.nodes} <= {0, 1}

    workspace.attach_extension("lcsh")
    try:
        merged = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=3, limit=2500)
        lcsh_nodes = [n for n in merged.nodes if n.pack_id == "lcsh"]
        assert len(lcsh_nodes) > 100, "a mounted tier-3 pack must be visible at T3"
        assert all(n.node_id.startswith("lcsh:") for n in lcsh_nodes)
        # The pack takes turns with core inside each tier, so it cannot be crowded out.
        assert any(n.pack_id == "core" for n in merged.nodes)
    finally:
        workspace.detach_extension("lcsh")


def test_tier_budget_is_a_tier_cap_not_a_per_pack_cap(workspace: KosWorkspace) -> None:
    """With many packs mounted, tier 1 must not swallow the budget and leave tier 3 empty.

    `LIMIT quota` runs inside each per-pack query, so ten mounted packs could hand one
    tier up to ten times its share. Tier 1 then consumed the whole budget and T2/T3
    rendered the same nodes: no tier-3 node and no lcsh/dila/periodo point was ever
    drawn, at any zoom.
    """
    mounted = ["unesco", "lcsh", "compendium", "glottolog"]
    try:
        for pack_id in mounted:
            if pack_id not in workspace.active_packages:
                workspace.attach_extension(pack_id)

        vp3 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=3, limit=2500)
        tiers = {n.min_zoom_tier for n in vp3.nodes}
        assert tiers == {0, 1, 2, 3}, f"every LoD tier needs a seat, got {tiers}"
        assert vp3.total_returned == 2500

        # No tier may exceed its share of the budget that is still unspent when it runs.
        # The per-pack-cap bug let tier 1 take ~4x its share (825 of 2500 -> 1274).
        counts = {tier: sum(1 for n in vp3.nodes if n.min_zoom_tier == tier) for tier in range(4)}
        spent = 0
        for tier in range(4):
            share = max(1, (2500 - spent) // (4 - tier))
            assert counts[tier] <= share, f"tier {tier} took {counts[tier]} of its {share} seats"
            spent += counts[tier]
        assert counts[3] > 100, "tier 3 must keep a real share at T3"

        # Every mounted pack that populates tier 3 must actually be represented there.
        deep_packs = {
            n.pack_id for n in vp3.nodes if n.min_zoom_tier == 3 and n.pack_id != "core"
        }
        assert {"lcsh", "compendium"} <= deep_packs, f"deep tiers starved: {deep_packs}"
    finally:
        for pack_id in mounted:
            if pack_id in workspace.active_packages:
                workspace.detach_extension(pack_id)


def test_tier0_anchor_fan_is_folded_out_of_the_edge_layer(workspace: KosWorkspace) -> None:
    """A hub keeps its point but loses its fan, so the map stops looking like a scribble.

    `unesco:ROOT` alone contributed 585 of the 1,393 edges in a full-map T1 viewport
    (42%), all one star, and `oac:ROOT` carries 10,000 children. The fan states
    membership, which the Voronoi partition and the extension bar already show, so it is
    the single largest source of visual noise on the map.
    """
    try:
        for pack_id in list(workspace.active_packages):
            if pack_id != "core":
                workspace.detach_extension(pack_id)
        workspace.attach_extension("unesco")

        vp1 = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=1, limit=2500)
        degree: dict = {}
        for edge in vp1.edges:
            degree[edge.source_id] = degree.get(edge.source_id, 0) + 1
            degree[edge.target_id] = degree.get(edge.target_id, 0) + 1
        assert vp1.edges
        assert max(degree.values()) <= 40, f"a hub survived the fold: {max(degree.values())}"
        assert vp1.folded_hub_nodes > 0
        # The hub itself is still a node on the map; only its edges are gone.
        assert any(n.node_id == "unesco:ROOT" for n in vp1.nodes)
        assert "unesco:ROOT" not in degree
    finally:
        if "unesco" in workspace.active_packages:
            workspace.detach_extension("unesco")


def test_fold_hub_edges_budgets_per_node_and_counts_only_hubs() -> None:
    """Unit-level check of the fold: a fan over budget goes, everything else stays."""
    from kos_engine.core.models import ViewportEdge
    from kos_engine.core.spatial import MAX_NODE_EDGES, _fold_hub_edges

    def edge(src: str, dst: str) -> ViewportEdge:
        return ViewportEdge(source_id=src, target_id=dst, relation_type="skos:broader", weight=1.0)

    # A 60-leaf star on `hub`, plus a readable 5-edge chain and a fan exactly on budget.
    star = [edge(f"leaf{i}", "hub") for i in range(60)]
    chain = [edge(f"c{i}", f"c{i + 1}") for i in range(5)]
    on_budget = [edge(f"ok{i}", "edge-of-budget") for i in range(MAX_NODE_EDGES)]
    kept, folded = _fold_hub_edges([*star, *chain, *on_budget])
    assert folded == 1
    assert not any("hub" in (e.source_id, e.target_id) for e in kept)
    assert len(kept) == len(chain) + MAX_NODE_EDGES

    # One edge over the budget folds just as hard.
    over = [edge(f"no{i}", "over-budget") for i in range(MAX_NODE_EDGES + 1)]
    assert _fold_hub_edges(over) == ([], 1)
    assert _fold_hub_edges([]) == ([], 0)




def test_order_by_is_skipped_on_constant_info_content_tiers(workspace: KosWorkspace) -> None:
    """A tier whose `info_content` is constant must not pay for an `ORDER BY` on it.

    `lcsh` tier 3 is 275,230 nodes with exactly one `info_content` value, so sorting
    them cannot change which nodes the tier budget keeps — yet SQLite still sorted the
    whole matched set, and that sorter dominated a full-map T3 viewport. Core tier 3
    carries 12,552 distinct values and must keep the ordering.
    """
    info = workspace.attach_extension("lcsh")
    try:
        assert 3 in info.tier_ic_flat, info.tier_ic_flat
        assert 3 in workspace.flat_ic_tiers("lcsh")
        assert 3 not in workspace.flat_ic_tiers("core")

        vp = workspace.query_viewport((0, 0, 10000, 10000), zoom_tier=3, limit=2500)
        deep_lcsh = [n for n in vp.nodes if n.pack_id == "lcsh" and n.min_zoom_tier == 3]
        assert len(deep_lcsh) > 100, "the pack must still reach the T3 viewport"
        assert len({n.info_content for n in deep_lcsh}) == 1
    finally:
        workspace.detach_extension("lcsh")
