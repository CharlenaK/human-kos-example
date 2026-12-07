"""Hierarchical taxonomy navigation primitives (atlas, top-down children, recursive subtree search).

Operates strictly read-only on L1 DB II (core + attached standard extension packs) using existing
indexes (idx_kos_nodes_parent, idx_kos_nodes_source, idx_kos_edges_target_rel) and avoids
GROUP BY on attached read-only SQLite databases (which triggers SQLITE_CANTOPEN under query_only).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Dict, List, Literal, Optional, Sequence, Set, Tuple

from kos_engine.core.models import (
    ALL_FACETS,
    FacetType,
    SubtreeSearchMatch,
    TaxonomyAtlasResponse,
    TaxonomyChildMode,
    TaxonomyChildrenResponse,
    TaxonomyNodeSummary,
    TaxonomyPackSection,
    TaxonomySortBy,
    TaxonomySubtreeResponse,
    TaxonomyTopology,
)
from kos_engine.core.pack_labels import pack_display_name
from kos_engine.core.text_utils import contains_cjk, extract_cjk_terms

if TYPE_CHECKING:
    from kos_engine.core.workspace import KosWorkspace

_ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_+-]{1,}", re.IGNORECASE)


def _sort_label_key(row: Dict) -> str:
    en = (row.get("canonical_label_en") or "").strip()
    zh = (row.get("canonical_label_zh") or "").strip()
    return (en or zh or str(row.get("node_id") or "")).lower()


def _active_standard_schemas(
    ws: "KosWorkspace",
    ext_packs: Optional[Sequence[str]] = None,
) -> List[Tuple[str, str]]:
    schemas: List[Tuple[str, str]] = [("core", "main")]
    requested = list(ext_packs) if ext_packs is not None else list(ws._attached.keys())
    for pid in requested:
        if pid == "core":
            continue
        info = ws.attach_extension(pid)
        if info.pack_kind == "standard":
            schemas.append((pid, info.db_alias))
    return schemas


def _count_direct_children(
    ws: "KosWorkspace",
    schemas: Sequence[Tuple[str, str]],
    node_ids: Sequence[str],
    effective_mode: Literal["parent_id", "broader"],
) -> Dict[str, int]:
    """Count distinct children per node across active schemas without using GROUP BY."""
    counts: Dict[str, int] = {nid: 0 for nid in node_ids}
    if not node_ids:
        return counts
    seen_pairs: Dict[str, Set[str]] = {nid: set() for nid in node_ids}

    chunk_size = 200
    for i in range(0, len(node_ids), chunk_size):
        chunk = list(node_ids[i : i + chunk_size])
        ph = ",".join("?" for _ in chunk)
        for _pid, sch in schemas:
            if effective_mode == "parent_id":
                rows = ws._con.execute(
                    f"SELECT parent_id, node_id FROM {sch}.kos_nodes WHERE parent_id IN ({ph})",
                    chunk,
                ).fetchall()
                for r in rows:
                    p = str(r["parent_id"])
                    if p in seen_pairs:
                        seen_pairs[p].add(str(r["node_id"]))
            else:
                rows = ws._con.execute(
                    f"""
                    SELECT target_id, source_id
                    FROM {sch}.kos_edges
                    WHERE target_id IN ({ph}) AND relation_type = 'skos:broader' AND polarity = 1
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    p = str(r["target_id"])
                    if p in seen_pairs:
                        seen_pairs[p].add(str(r["source_id"]))

    for nid, children_set in seen_pairs.items():
        counts[nid] = len(children_set)
    return counts


def _to_node_summary(
    row: Dict,
    pack_id: str,
    child_count: int = 0,
    children: Optional[List[TaxonomyNodeSummary]] = None,
) -> TaxonomyNodeSummary:
    return TaxonomyNodeSummary(
        node_id=str(row["node_id"]),
        facet_type=row["facet_type"],
        pack_id=pack_id,
        source_id=str(row.get("source_id") or ""),
        canonical_label_en=row.get("canonical_label_en"),
        canonical_label_zh=row.get("canonical_label_zh"),
        depth=int(row.get("depth", 0)),
        is_root=bool(row.get("is_root", 0)),
        info_content=float(row.get("info_content", 1.0)),
        breadcrumb_path=str(row.get("breadcrumb_path") or ""),
        child_count=child_count,
        is_leaf=(child_count == 0),
        license_spdx=str(row.get("license_spdx") or ""),
        dist_tier=str(row.get("dist_tier") or "dist_core"),
        children=children or [],
    )


def _query_children_rows(
    ws: "KosWorkspace",
    schemas: Sequence[Tuple[str, str]],
    parent_id: str,
    effective_mode: Literal["parent_id", "broader"],
    facet: Optional[FacetType] = None,
) -> List[Tuple[str, Dict]]:
    """Fetch deduplicated child rows across schemas; core wins on shared bridge ids."""
    out: List[Tuple[str, Dict]] = []
    seen_ids: Set[str] = set()
    facet_clause = "AND n.facet_type = ?" if facet else ""

    for pid, sch in schemas:
        params: List = [parent_id]
        if facet:
            params.append(facet)
        if effective_mode == "parent_id":
            rows = ws._con.execute(
                f"""
                SELECT n.node_id, n.facet_type, n.source_id, n.canonical_label_en,
                       n.canonical_label_zh, n.depth, n.is_root, n.info_content,
                       n.breadcrumb_path, n.definition_summary,
                       pr.license_spdx, pr.dist_tier
                FROM {sch}.kos_nodes n
                JOIN {sch}.kos_provenance pr ON pr.source_id = n.source_id
                WHERE n.parent_id = ? {facet_clause}
                """,
                params,
            ).fetchall()
        else:
            rows = ws._con.execute(
                f"""
                SELECT n.node_id, n.facet_type, n.source_id, n.canonical_label_en,
                       n.canonical_label_zh, n.depth, n.is_root, n.info_content,
                       n.breadcrumb_path, n.definition_summary,
                       pr.license_spdx, pr.dist_tier
                FROM {sch}.kos_edges e
                JOIN {sch}.kos_nodes n ON n.node_id = e.source_id
                JOIN {sch}.kos_provenance pr ON pr.source_id = n.source_id
                WHERE e.target_id = ?
                  AND e.relation_type = 'skos:broader'
                  AND e.polarity = 1
                  {facet_clause}
                """,
                params,
            ).fetchall()

        for r in rows:
            nid = str(r["node_id"])
            if nid in seen_ids or nid == parent_id:
                continue
            seen_ids.add(nid)
            out.append((pid, dict(r)))
    return out


def _detect_broader_dag(ws: "KosWorkspace", sch: str, source_id: str) -> bool:
    """Return True if a flat-depth vocabulary still carries non-root skos:broader edges."""
    row = ws._con.execute(
        f"""
        SELECT 1
        FROM {sch}.kos_edges e
        JOIN {sch}.kos_nodes tgt ON tgt.node_id = e.target_id
        WHERE e.relation_type = 'skos:broader'
          AND e.polarity = 1
          AND tgt.source_id = ?
          AND tgt.is_root = 0
        LIMIT 1
        """,
        (source_id,),
    ).fetchone()
    return row is not None


def _topology_hint(topology: TaxonomyTopology, has_embeddings: bool, total_nodes: int) -> str:
    if topology == "small_enum":
        return f"Small complete set ({total_nodes} nodes); pick directly from the listed nodes without extra search."
    if topology == "tree":
        emb_note = "" if has_embeddings else " (0 offline embeddings: prefer tree drill-down + BM25)"
        return (
            "Deep hierarchy: use list_children for top-down traversal/range slicing "
            f"or search_subtree for recursive branch scanning{emb_note}."
        )
    if topology == "broader_dag":
        return (
            "Flat depth but rich skos:broader DAG (0 embeddings): anchor via BM25 search_facet first, "
            "then navigate narrower concepts with list_children(mode='broader') or search_subtree(mode='broader')."
        )
    emb_note = "hybrid search_facet" if has_embeddings else "BM25 search_facet (0 offline embeddings)"
    return f"Flat vocabulary ({total_nodes} depth-1 nodes, no L2 tree): use {emb_note} rather than listing all children."


def get_taxonomy_atlas(
    ws: "KosWorkspace",
    *,
    facet: Optional[FacetType] = None,
    ext_packs: Optional[Sequence[str]] = None,
    max_l1_per_root: int = 12,
    max_l2_per_l1: int = 6,
    include_l2: bool = True,
) -> TaxonomyAtlasResponse:
    """Return a compact, topology-aware overview of roots and shallow levels per pack and facet."""
    max_l1_per_root = max(1, min(int(max_l1_per_root), 50))
    max_l2_per_l1 = max(1, min(int(max_l2_per_l1), 20))
    target_facets: Tuple[FacetType, ...] = (facet,) if facet else ALL_FACETS

    with ws._lock:
        schemas = _active_standard_schemas(ws, ext_packs=ext_packs)
        sections: List[TaxonomyPackSection] = []
        all_touched_node_ids: List[str] = []
        touched_packs: Set[str] = {"core"}

        for pid, sch in schemas:
            has_embeddings = True if pid == "core" else bool(ws._attached[pid].has_embeddings)
            prov_rows = ws._con.execute(
                f"SELECT source_id, license_spdx, dist_tier FROM {sch}.kos_provenance"
            ).fetchall()
            prov_map = {str(r["source_id"]): (str(r["license_spdx"]), str(r["dist_tier"])) for r in prov_rows}

            for src_id, (lic_spdx, dist_tier) in prov_map.items():
                for f in target_facets:
                    stat = ws._con.execute(
                        f"""
                        SELECT COUNT(*), COALESCE(MAX(depth), 0)
                        FROM {sch}.kos_nodes
                        WHERE source_id = ? AND facet_type = ?
                        """,
                        (src_id, f),
                    ).fetchone()
                    total = int(stat[0] or 0)
                    if total == 0:
                        continue
                    max_depth = int(stat[1] or 0)
                    touched_packs.add(pid)

                    if total <= 40:
                        topology: TaxonomyTopology = "small_enum"
                    elif max_depth <= 1:
                        topology = "broader_dag" if _detect_broader_dag(ws, sch, src_id) else "flat_pool"
                    else:
                        topology = "tree"

                    roots_out: List[TaxonomyNodeSummary] = []

                    if topology == "small_enum":
                        rows = ws._con.execute(
                            f"""
                            SELECT node_id, facet_type, source_id, canonical_label_en, canonical_label_zh,
                                   depth, is_root, info_content, breadcrumb_path
                            FROM {sch}.kos_nodes
                            WHERE source_id = ? AND facet_type = ? AND is_root = 0
                            LIMIT 40
                            """,
                            (src_id, f),
                        ).fetchall()
                        node_dicts = [
                            {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier} for r in rows
                        ]
                        node_dicts.sort(key=lambda d: (-float(d["info_content"]), _sort_label_key(d)))
                        counts = _count_direct_children(
                            ws, [(pid, sch)], [str(d["node_id"]) for d in node_dicts], "parent_id"
                        )
                        for d in node_dicts:
                            nid = str(d["node_id"])
                            all_touched_node_ids.append(nid)
                            roots_out.append(_to_node_summary(d, pid, child_count=counts.get(nid, 0)))

                    elif topology in ("flat_pool", "broader_dag"):
                        root_rows = ws._con.execute(
                            f"""
                            SELECT node_id, facet_type, source_id, canonical_label_en, canonical_label_zh,
                                   depth, is_root, info_content, breadcrumb_path
                            FROM {sch}.kos_nodes
                            WHERE source_id = ? AND facet_type = ? AND depth = 0
                            LIMIT 10
                            """,
                            (src_id, f),
                        ).fetchall()
                        for r in root_rows:
                            d = {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier}
                            nid = str(d["node_id"])
                            all_touched_node_ids.append(nid)
                            roots_out.append(
                                _to_node_summary(d, pid, child_count=max(0, total - len(root_rows)))
                            )

                    else:
                        root_rows = ws._con.execute(
                            f"""
                            SELECT node_id, facet_type, source_id, canonical_label_en, canonical_label_zh,
                                   depth, is_root, info_content, breadcrumb_path
                            FROM {sch}.kos_nodes
                            WHERE source_id = ? AND facet_type = ? AND depth = 0
                            LIMIT 25
                            """,
                            (src_id, f),
                        ).fetchall()
                        if not root_rows:
                            root_rows = ws._con.execute(
                                f"""
                                SELECT node_id, facet_type, source_id, canonical_label_en, canonical_label_zh,
                                       depth, is_root, info_content, breadcrumb_path
                                FROM {sch}.kos_nodes
                                WHERE source_id = ? AND facet_type = ? AND depth = 1
                                LIMIT 60
                                """,
                                (src_id, f),
                            ).fetchall()
                            root_dicts = [
                                {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier} for r in root_rows
                            ]
                            root_counts = _count_direct_children(
                                ws, [(pid, sch)], [str(d["node_id"]) for d in root_dicts], "parent_id"
                            )
                            root_dicts.sort(
                                key=lambda d: (-root_counts.get(str(d["node_id"]), 0), -float(d["info_content"]))
                            )
                            root_dicts = root_dicts[:max_l1_per_root]
                            for d in root_dicts:
                                nid = str(d["node_id"])
                                all_touched_node_ids.append(nid)
                                roots_out.append(_to_node_summary(d, pid, child_count=root_counts.get(nid, 0)))
                        else:
                            root_dicts = [
                                {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier} for r in root_rows
                            ]
                            root_dicts.sort(key=_sort_label_key)
                            root_counts = _count_direct_children(
                                ws, [(pid, sch)], [str(d["node_id"]) for d in root_dicts], "parent_id"
                            )
                            for rd in root_dicts:
                                r_id = str(rd["node_id"])
                                all_touched_node_ids.append(r_id)
                                r_child_total = root_counts.get(r_id, 0)
                                l1_rows = ws._con.execute(
                                    f"""
                                    SELECT node_id, facet_type, source_id, canonical_label_en, canonical_label_zh,
                                           depth, is_root, info_content, breadcrumb_path
                                    FROM {sch}.kos_nodes
                                    WHERE parent_id = ? AND facet_type = ?
                                    LIMIT ?
                                    """,
                                    (r_id, f, max(max_l1_per_root * 3, 50)),
                                ).fetchall()
                                l1_dicts = [
                                    {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier} for r in l1_rows
                                ]
                                l1_counts = _count_direct_children(
                                    ws, [(pid, sch)], [str(d["node_id"]) for d in l1_dicts], "parent_id"
                                )
                                l1_dicts.sort(
                                    key=lambda d: (
                                        -l1_counts.get(str(d["node_id"]), 0),
                                        -float(d["info_content"]),
                                        _sort_label_key(d),
                                    )
                                )
                                l1_dicts = l1_dicts[:max_l1_per_root]

                                l1_summaries: List[TaxonomyNodeSummary] = []
                                should_preview_l2 = (
                                    include_l2 and len(l1_dicts) <= max_l1_per_root and r_child_total <= 50
                                )
                                for l1d in l1_dicts:
                                    l1_id = str(l1d["node_id"])
                                    all_touched_node_ids.append(l1_id)
                                    l2_summaries: List[TaxonomyNodeSummary] = []
                                    if should_preview_l2 and l1_counts.get(l1_id, 0) > 0:
                                        l2_rows = ws._con.execute(
                                            f"""
                                            SELECT node_id, facet_type, source_id, canonical_label_en,
                                                   canonical_label_zh, depth, is_root, info_content, breadcrumb_path
                                            FROM {sch}.kos_nodes
                                            WHERE parent_id = ? AND facet_type = ?
                                            LIMIT ?
                                            """,
                                            (l1_id, f, max_l2_per_l1 * 2),
                                        ).fetchall()
                                        l2_dicts = [
                                            {**dict(r), "license_spdx": lic_spdx, "dist_tier": dist_tier}
                                            for r in l2_rows
                                        ]
                                        l2_counts = _count_direct_children(
                                            ws, [(pid, sch)], [str(d["node_id"]) for d in l2_dicts], "parent_id"
                                        )
                                        l2_dicts.sort(
                                            key=lambda d: (-float(d["info_content"]), _sort_label_key(d))
                                        )
                                        for l2d in l2_dicts[:max_l2_per_l1]:
                                            l2_id = str(l2d["node_id"])
                                            all_touched_node_ids.append(l2_id)
                                            l2_summaries.append(
                                                _to_node_summary(l2d, pid, child_count=l2_counts.get(l2_id, 0))
                                            )
                                    l1_summaries.append(
                                        _to_node_summary(
                                            l1d,
                                            pid,
                                            child_count=l1_counts.get(l1_id, 0),
                                            children=l2_summaries,
                                        )
                                    )
                                roots_out.append(
                                    _to_node_summary(
                                        rd,
                                        pid,
                                        child_count=r_child_total,
                                        children=l1_summaries,
                                    )
                                )

                    sections.append(
                        TaxonomyPackSection(
                            pack_id=pid,
                            pack_label=pack_display_name(pid),
                            source_id=src_id,
                            facet_type=f,
                            topology=topology,
                            total_nodes=total,
                            has_embeddings=has_embeddings,
                            max_depth=max_depth,
                            navigation_hint=_topology_hint(topology, has_embeddings, total),
                            roots=roots_out,
                        )
                    )

        facet_order = {f: idx for idx, f in enumerate(ALL_FACETS)}
        sections.sort(
            key=lambda s: (facet_order.get(s.facet_type, 99), 0 if s.pack_id == "core" else 1, -s.total_nodes)
        )
        boundary = ws.inspect_license_boundary(
            node_ids=all_touched_node_ids[:200],
            pack_ids=sorted(touched_packs),
        )
        return TaxonomyAtlasResponse(
            active_packages=ws.active_packages,
            facets_included=list(target_facets),
            sections=sections,
            license_boundary=boundary,
        )


def list_children(
    ws: "KosWorkspace",
    node_id: str,
    *,
    mode: TaxonomyChildMode = "auto",
    sort_by: TaxonomySortBy = "info_content",
    label_min: Optional[str] = None,
    label_max: Optional[str] = None,
    facet: Optional[FacetType] = None,
    offset: int = 0,
    limit: int = 50,
    ext_packs: Optional[Sequence[str]] = None,
) -> TaxonomyChildrenResponse:
    """List direct children of node_id with optional lexicographic range narrowing and leaf flags."""
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200))

    with ws._lock:
        schemas = _active_standard_schemas(ws, ext_packs=ext_packs)
        parent_row = ws.get_node(node_id)
        if parent_row is None:
            raise ValueError(f"Node '{node_id}' not found in core or attached packs")
        parent_pack = str(parent_row.get("pack_id", "core"))

        effective_mode: Literal["parent_id", "broader"]
        if mode == "broader":
            effective_mode = "broader"
            raw_children = _query_children_rows(ws, schemas, node_id, "broader", facet=facet)
        elif mode == "parent_id":
            effective_mode = "parent_id"
            raw_children = _query_children_rows(ws, schemas, node_id, "parent_id", facet=facet)
        else:
            raw_children = _query_children_rows(ws, schemas, node_id, "parent_id", facet=facet)
            if raw_children:
                effective_mode = "parent_id"
            else:
                broader_children = _query_children_rows(ws, schemas, node_id, "broader", facet=facet)
                effective_mode = "broader" if broader_children else "parent_id"
                raw_children = broader_children

        if label_min or label_max:
            lo = (label_min or "").strip().lower()
            hi = (label_max or "").strip().lower()
            filtered: List[Tuple[str, Dict]] = []
            for pid, d in raw_children:
                key = _sort_label_key(d)
                zh_key = (d.get("canonical_label_zh") or "").strip().lower()
                in_en = (not lo or key >= lo) and (not hi or key <= hi)
                in_zh = bool(zh_key) and (not lo or zh_key >= lo) and (not hi or zh_key <= hi)
                if in_en or in_zh:
                    filtered.append((pid, d))
            raw_children = filtered

        if sort_by == "label":
            raw_children.sort(key=lambda item: (_sort_label_key(item[1]), str(item[1]["node_id"])))
        elif sort_by == "node_id":
            raw_children.sort(key=lambda item: str(item[1]["node_id"]))
        else:
            raw_children.sort(key=lambda item: (-float(item[1].get("info_content", 1.0)), _sort_label_key(item[1])))

        total_children = len(raw_children)
        page = raw_children[offset : offset + limit]
        child_ids = [str(d["node_id"]) for _, d in page]
        child_counts = _count_direct_children(ws, schemas, child_ids, effective_mode)

        children_out = [
            _to_node_summary(d, pid, child_count=child_counts.get(str(d["node_id"]), 0))
            for pid, d in page
        ]
        parent_summary = _to_node_summary(parent_row, parent_pack, child_count=total_children)
        touched_packs = sorted({parent_pack, *(c.pack_id for c in children_out)})
        boundary = ws.inspect_license_boundary(
            node_ids=[node_id, *(c.node_id for c in children_out)],
            pack_ids=touched_packs,
        )
        return TaxonomyChildrenResponse(
            parent_node=parent_summary,
            mode=mode,
            effective_mode=effective_mode,
            total_children=total_children,
            offset=offset,
            limit=limit,
            has_more=(offset + len(children_out) < total_children),
            sort_by=sort_by,
            label_min=label_min,
            label_max=label_max,
            children=children_out,
            license_boundary=boundary,
        )


def _score_subtree_query(query_text: Optional[str], tokens: Sequence[str], row: Dict) -> float:
    if not query_text:
        return 1.0
    q_low = query_text.strip().lower()
    zh = (row.get("canonical_label_zh") or "").lower()
    en = (row.get("canonical_label_en") or "").lower()
    bc = (row.get("breadcrumb_path") or "").lower()
    defn = (row.get("definition_summary") or "").lower()
    label_blob = f"{zh} {en}"
    full_blob = f"{label_blob} {bc} {defn}"

    score = 0.0
    if q_low and q_low in label_blob:
        score += 4.0
    elif q_low and q_low in full_blob:
        score += 2.0

    for tok in tokens:
        if tok in label_blob:
            score += 1.5
        elif tok in bc:
            score += 0.8
        elif tok in defn:
            score += 0.4
    return score


def _extract_query_tokens(query_text: Optional[str]) -> List[str]:
    if not query_text or not query_text.strip():
        return []
    tokens: List[str] = []
    seen: Set[str] = set()
    for w in _ASCII_WORD_RE.findall(query_text.lower()):
        if w not in seen:
            seen.add(w)
            tokens.append(w)
    if contains_cjk(query_text):
        for t in extract_cjk_terms(query_text, max_terms=12):
            tl = t.lower()
            if tl not in seen:
                seen.add(tl)
                tokens.append(tl)
    return tokens


def search_subtree(
    ws: "KosWorkspace",
    root_node_id: str,
    *,
    query_text: Optional[str] = None,
    mode: TaxonomyChildMode = "auto",
    max_depth: int = 3,
    leaves_only: bool = False,
    min_ic: float = 0.0,
    limit: int = 30,
    max_visited: int = 1500,
    ext_packs: Optional[Sequence[str]] = None,
) -> TaxonomySubtreeResponse:
    """Bounded recursive BFS search inside a taxonomy subtree with optional leaf scan and query filter."""
    max_depth = max(1, min(int(max_depth), 6))
    limit = max(1, min(int(limit), 100))
    max_visited = max(50, min(int(max_visited), 5000))

    with ws._lock:
        schemas = _active_standard_schemas(ws, ext_packs=ext_packs)
        root_row = ws.get_node(root_node_id)
        if root_row is None:
            raise ValueError(f"Root node '{root_node_id}' not found in core or attached packs")
        root_pack = str(root_row.get("pack_id", "core"))

        if mode == "broader":
            effective_mode: Literal["parent_id", "broader"] = "broader"
        elif mode == "parent_id":
            effective_mode = "parent_id"
        else:
            direct = _query_children_rows(ws, schemas, root_node_id, "parent_id")
            if direct:
                effective_mode = "parent_id"
            else:
                effective_mode = "broader" if _query_children_rows(ws, schemas, root_node_id, "broader") else "parent_id"

        tokens = _extract_query_tokens(query_text)
        visited: Set[str] = {root_node_id}
        discovered: List[Tuple[str, Dict, int]] = []
        frontier: List[str] = [root_node_id]
        truncated = False

        for rel_depth in range(1, max_depth + 1):
            if not frontier or len(visited) >= max_visited:
                break
            next_frontier: List[str] = []
            chunk_size = 150
            for i in range(0, len(frontier), chunk_size):
                chunk = frontier[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                for pid, sch in schemas:
                    if effective_mode == "parent_id":
                        rows = ws._con.execute(
                            f"""
                            SELECT n.node_id, n.facet_type, n.source_id, n.canonical_label_en,
                                   n.canonical_label_zh, n.depth, n.is_root, n.info_content,
                                   n.breadcrumb_path, n.definition_summary,
                                   pr.license_spdx, pr.dist_tier
                            FROM {sch}.kos_nodes n
                            JOIN {sch}.kos_provenance pr ON pr.source_id = n.source_id
                            WHERE n.parent_id IN ({ph})
                            """,
                            chunk,
                        ).fetchall()
                    else:
                        rows = ws._con.execute(
                            f"""
                            SELECT n.node_id, n.facet_type, n.source_id, n.canonical_label_en,
                                   n.canonical_label_zh, n.depth, n.is_root, n.info_content,
                                   n.breadcrumb_path, n.definition_summary,
                                   pr.license_spdx, pr.dist_tier
                            FROM {sch}.kos_edges e
                            JOIN {sch}.kos_nodes n ON n.node_id = e.source_id
                            JOIN {sch}.kos_provenance pr ON pr.source_id = n.source_id
                            WHERE e.target_id IN ({ph})
                              AND e.relation_type = 'skos:broader'
                              AND e.polarity = 1
                            """,
                            chunk,
                        ).fetchall()

                    for r in rows:
                        nid = str(r["node_id"])
                        if nid in visited:
                            continue
                        if len(visited) >= max_visited:
                            truncated = True
                            break
                        visited.add(nid)
                        d = dict(r)
                        discovered.append((pid, d, rel_depth))
                        next_frontier.append(nid)
                    if truncated:
                        break
                if truncated:
                    break
            frontier = next_frontier

        scored: List[Tuple[str, Dict, int, float]] = []
        for pid, d, rel_depth in discovered:
            if float(d.get("info_content", 0.0)) < float(min_ic):
                continue
            sc = _score_subtree_query(query_text, tokens, d)
            if query_text and sc <= 0.0:
                continue
            scored.append((pid, d, rel_depth, sc))

        if leaves_only:
            all_ids = [str(d["node_id"]) for _, d, _, _ in scored]
            counts = _count_direct_children(ws, schemas, all_ids, effective_mode)
            scored = [item for item in scored if counts.get(str(item[1]["node_id"]), 0) == 0]
        else:
            counts = {}

        scored.sort(
            key=lambda item: (-item[3], -float(item[1].get("info_content", 0.0)), item[2], _sort_label_key(item[1]))
        )
        top_items = scored[:limit]

        if not leaves_only and top_items:
            counts = _count_direct_children(
                ws, schemas, [str(d["node_id"]) for _, d, _, _ in top_items], effective_mode
            )

        root_counts = _count_direct_children(ws, schemas, [root_node_id], effective_mode)
        root_summary = _to_node_summary(root_row, root_pack, child_count=root_counts.get(root_node_id, 0))

        matches = [
            SubtreeSearchMatch(
                node=_to_node_summary(d, pid, child_count=counts.get(str(d["node_id"]), 0)),
                relative_depth=rel_depth,
                match_score=round(sc, 4),
            )
            for pid, d, rel_depth, sc in top_items
        ]
        touched_packs = sorted({root_pack, *(m.node.pack_id for m in matches)})
        boundary = ws.inspect_license_boundary(
            node_ids=[root_node_id, *(m.node.node_id for m in matches)],
            pack_ids=touched_packs,
        )
        return TaxonomySubtreeResponse(
            root_node=root_summary,
            query_text=query_text,
            mode=mode,
            effective_mode=effective_mode,
            max_depth=max_depth,
            leaves_only=leaves_only,
            visited_count=len(visited) - 1,
            truncated=truncated,
            matches=matches,
            license_boundary=boundary,
        )
