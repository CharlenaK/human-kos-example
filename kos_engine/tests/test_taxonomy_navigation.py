"""Tests for FEAT-17 hierarchical taxonomy navigation primitives (atlas, list_children, search_subtree)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kos_engine.api.http_app import create_app
from kos_engine.api.mcp_server import create_mcp_server
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.core.workspace import KosWorkspace

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
L1_CORE = Path(
    os.environ.get("KOS_CORE_DB")
    or next(
        (
            str(b / r)
            for b in (REPO_ROOT, REPO_ROOT.parent)
            for r in ("kos_build/release/human_kos_core.sqlite", "data/human_kos_core.sqlite")
            if (b / r).is_file()
        ),
        str(REPO_ROOT / "data" / "human_kos_core.sqlite"),
    )
)
L1_EXT_DIR = Path(os.environ.get("KOS_EXT_DIR") or (L1_CORE.parent / "human_kos_ext"))


@pytest.fixture()
def env(tmp_path: Path):
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    client = TestClient(app)
    mcp = create_mcp_server(ws, bridge, api_origin="http://127.0.0.1:8787")
    yield ws, bridge, client, mcp
    bridge.close()
    ws.close()


def test_taxonomy_atlas_classifies_core_topologies_and_enumerates_stance(env) -> None:
    ws, _, _, _ = env
    t0 = time.perf_counter()
    atlas = ws.get_taxonomy_atlas(include_l2=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 2000
    by_key = {(s.pack_id, s.source_id, s.facet_type): s for s in atlas.sections}

    # OA_TREE is a deep tree with roots -> L1 -> L2
    oa_tree = by_key[("core", "OA_TREE", "DOMAIN")]
    assert oa_tree.topology == "tree"
    assert len(oa_tree.roots) == 4
    assert any(len(r.children) > 0 for r in oa_tree.roots)
    assert any(len(l1.children) > 0 for r in oa_tree.roots for l1 in r.children)

    # OA_CONCEPT is a flat pool (10,000 depth-1 nodes, no L2)
    oa_concept = by_key[("core", "OA_CONCEPT", "DOMAIN")]
    assert oa_concept.topology == "flat_pool"
    assert len(oa_concept.roots) == 1
    assert oa_concept.roots[0].children == []

    # STANCE (AEI + CUSTOM_SELF) are small_enum with all 10 active nodes listed directly
    stance_sections = [s for s in atlas.sections if s.facet_type == "STANCE"]
    assert all(s.topology == "small_enum" for s in stance_sections)
    stance_nodes = [n for s in stance_sections for n in s.roots]
    assert len(stance_nodes) == 10


def test_taxonomy_atlas_handles_attached_extensions_without_cantopen(env) -> None:
    ws, _, _, _ = env
    # Mix deep tree (unesco, aat), broader_dag (lcsh), flat_pool (dila), and non-standard (cn_rel)
    packs = ["unesco", "lcsh", "dila", "cn_rel"]
    available = [p for p in packs if (L1_EXT_DIR / f"{p}.sqlite").is_file()]
    if not available:
        pytest.skip("Extension packs not present")

    atlas = ws.get_taxonomy_atlas(ext_packs=available, include_l2=False)
    by_pack = {s.pack_id: s for s in atlas.sections}
    assert "cn_rel" not in by_pack
    if "unesco" in available:
        assert by_pack["unesco"].topology == "tree"
        assert atlas.license_boundary.share_alike_triggered is True
    if "lcsh" in available:
        assert by_pack["lcsh"].topology == "broader_dag"
        assert by_pack["lcsh"].has_embeddings is False
    if "dila" in available:
        assert by_pack["dila"].topology == "flat_pool"
        assert by_pack["dila"].has_embeddings is False


def test_list_children_top_down_range_narrowing_and_broader_dag(env) -> None:
    ws, _, _, _ = env
    # Drill down ACM_CCS root -> L1 -> L2
    ccs = ws.list_children("ccs:ROOT", sort_by="label", limit=50)
    assert ccs.effective_mode == "parent_id"
    assert ccs.total_children == 13
    assert all(c.facet_type == "PROCESS" for c in ccs.children)
    assert any(not c.is_leaf and c.child_count > 0 for c in ccs.children)

    # Lexicographic range narrowing (binary/multi-way slice)
    narrowed = ws.list_children("ccs:ROOT", sort_by="label", label_min="c", label_max="n", limit=50)
    assert 0 < narrowed.total_children < ccs.total_children
    for c in narrowed.children:
        en = (c.canonical_label_en or "").lower()
        zh = (c.canonical_label_zh or "").lower()
        assert ("c" <= en <= "n") or (zh and "c" <= zh <= "n")

    # LCSH skos:broader DAG navigation when attached
    if (L1_EXT_DIR / "lcsh.sqlite").is_file():
        ws.attach_extension("lcsh")
        row = ws._con.execute(
            "SELECT target_id FROM ext_lcsh.kos_edges WHERE relation_type='skos:broader' AND target_id != 'lcsh:ROOT' LIMIT 1"
        ).fetchone()
        assert row is not None
        res = ws.list_children(str(row[0]), mode="auto", limit=20)
        assert res.effective_mode == "broader"
        assert res.total_children >= 1


def test_search_subtree_recursive_query_and_leaves_only(env) -> None:
    ws, _, _, _ = env
    # Recursive search under ACM_CCS root for machine learning
    res = ws.search_subtree("ccs:ROOT", query_text="machine learning", max_depth=4, limit=15)
    assert res.visited_count > 50
    assert len(res.matches) >= 1
    assert any("learning" in (m.node.canonical_label_en or "").lower() for m in res.matches)

    # Leaves-only sequential scan under one OA_TREE domain root
    oa_roots = ws.get_taxonomy_atlas(facet="DOMAIN", include_l2=False)
    oa_sec = next(s for s in oa_roots.sections if s.source_id == "OA_TREE")
    first_root_id = oa_sec.roots[0].node_id
    leaves = ws.search_subtree(first_root_id, max_depth=3, leaves_only=True, limit=20)
    assert len(leaves.matches) >= 1
    assert all(m.node.is_leaf and m.node.child_count == 0 for m in leaves.matches)


@pytest.mark.asyncio
async def test_taxonomy_http_and_mcp_surfaces(env) -> None:
    _, _, client, mcp = env

    r_atlas = client.get("/v1/taxonomy/atlas?facet=PROCESS&include_l2=true")
    assert r_atlas.status_code == 200
    assert r_atlas.json()["facets_included"] == ["PROCESS"]

    r_children = client.get("/v1/taxonomy/children/ccs:ROOT?sort_by=label&limit=10")
    assert r_children.status_code == 200
    assert r_children.json()["total_children"] == 13

    r_sub = client.post(
        "/v1/taxonomy/search-subtree",
        json={"root_node_id": "ccs:ROOT", "query_text": "security", "max_depth": 3, "limit": 10},
    )
    assert r_sub.status_code == 200
    assert len(r_sub.json()["matches"]) >= 1

    # MCP exposes the 3 read-only navigation tools and still forbids kos_attach_session
    tool_names = {t.name for t in await mcp.list_tools()}
    assert {"kos_get_taxonomy_atlas", "kos_list_children", "kos_search_subtree"} <= tool_names
    assert "kos_attach_session" not in tool_names

    raw = await mcp.call_tool("kos_list_children", {"node_id": "ccs:ROOT", "limit": 5})
    blocks = raw.content if hasattr(raw, "content") else raw[0]
    parsed = json.loads(blocks[0].text)
    assert parsed["total_children"] == 13
