"""2D Knowledge World Map spatial viewport (R*Tree + 4-tier LoD) and Voronoi partitions."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from kos_engine.core.models import (
    ALL_FACETS,
    FacetType,
    MapPartitionGeoJSON,
    ViewportEdge,
    ViewportNode,
    ViewportResponse,
)

if TYPE_CHECKING:
    from kos_engine.core.workspace import KosWorkspace

MAX_VIEWPORT_LIMIT = 5000
MAX_VIEWPORT_EDGES = 3000
# Per-node fan budget: a node is drawn with at most this many incident edges. Around 30
# rays still read as a fan you can trace; past ~40 it reads as a scribble, and the named
# offenders on the map are `unesco:ROOT` (585), `glotto:ROOT` (73) and `onet:ROOT` (41).
MAX_NODE_EDGES = 32

# Frozen layout domain (see `layout_version`), used to pick a scan strategy.
_WORLD_SPAN = 10000.0
# Above this bbox-to-world area ratio the R*Tree join stops being selective and its
# per-row node lookups dominate, so a straight table scan is much cheaper.
_SCAN_AREA_FRACTION = 0.10

# The frozen UMAP layout is shared by the core pack and every standard extension pack
# (`layout_version = umap-n15-d01-cos-s42-v1`, same 0–10000 coordinate domain), so one
# bbox query stays meaningful across schemas.
_NODE_SQL = """
    SELECT n.node_id, n.spatial_id, n.facet_type,
           n.canonical_label_en, n.canonical_label_zh,
           n.breadcrumb_path, n.info_content,
           n.map_x, n.map_y, n.domain_partition_id, n.min_zoom_tier,
           n.source_id, pr.license_spdx, pr.dist_tier
    FROM {schema}.kos_spatial s
    JOIN {schema}.kos_nodes n ON n.spatial_id = s.id
    JOIN {schema}.kos_provenance pr ON pr.source_id = n.source_id
    WHERE s.max_x >= ? AND s.min_x <= ?
      AND s.max_y >= ? AND s.min_y <= ?
      AND n.min_zoom_tier = ?
      AND n.facet_type IN ({facet_ph})
    {order_by}
    LIMIT ?
"""

# Same result shape as `_NODE_SQL`, but driven by the plain node coordinates. Large
# packs (lcsh: 275k nodes) otherwise pay hundreds of thousands of R*Tree row lookups for
# a whole-map viewport: 4.3 s via the R*Tree vs <150 ms here.
_NODE_SCAN_SQL = """
    SELECT n.node_id, n.spatial_id, n.facet_type,
           n.canonical_label_en, n.canonical_label_zh,
           n.breadcrumb_path, n.info_content,
           n.map_x, n.map_y, n.domain_partition_id, n.min_zoom_tier,
           n.source_id, pr.license_spdx, pr.dist_tier
    FROM {schema}.kos_nodes n
    JOIN {schema}.kos_provenance pr ON pr.source_id = n.source_id
    WHERE n.map_x >= ? AND n.map_x <= ?
      AND n.map_y >= ? AND n.map_y <= ?
      AND n.min_zoom_tier = ?
      AND n.facet_type IN ({facet_ph})
    {order_by}
    LIMIT ?
"""

_EDGE_SQL = """
    SELECT source_id, target_id, relation_type, weight, polarity
    FROM {schema}.kos_edges
    WHERE polarity = 1
      AND source_id IN ({ph})
      AND target_id IN ({ph})
    ORDER BY CASE relation_type
        WHEN 'oa:cooccur' THEN 0
        WHEN 'skos:closeMatch' THEN 1
        WHEN 'skos:related' THEN 2
        ELSE 3
    END, weight DESC
    LIMIT ?
"""

_PARTITION_SQL = """
    SELECT partition_id, facet_type, label_en, label_zh, layout_version,
           centroid_x, centroid_y, min_x, max_x, min_y, max_y,
           polygon_geojson, node_count
    FROM {schema}.kos_map_partitions
    {where}
    ORDER BY facet_type, node_count DESC
"""


def _fold_hub_edges(edges: List[ViewportEdge]) -> Tuple[List[ViewportEdge], int]:
    """Drop every edge incident to a node drawn with more than `MAX_NODE_EDGES` edges.

    Vocabulary anchors are the worst offenders -- `oac:ROOT` has 10,000 `skos:broader`
    children, `lcsh:ROOT` 275,230, `unesco:ROOT` 585, `onet:ROOT` 41 -- but the rule is
    not about anchors: a taxonomy branch wired to 380 of its children (`glotto:book1242`)
    or 1,283 (`lcsh:sh85088084`) scribbles just as badly, and those are ordinary concepts.
    What hurts is the fan size, so that is what gets budgeted. The node itself stays on
    the map as a point; only the star collapses, and the inspector still lists the
    neighbours on demand.

    Folding is viewport-relative, which is the point: zoomed into one branch, the same
    node has a handful of neighbours in view and keeps its edges.

    One pass is exact: every node above the budget is folded at once, and folding only
    removes edges, so no surviving node can rise above the budget afterwards. Sound
    against the `MAX_VIEWPORT_EDGES` fetch cap, because a node is folded only once the
    edges already fetched exceed the budget -- truncation can leave a hub unfolded, but
    can never fold a node that reads fine.
    """
    degree: Dict[str, int] = {}
    for edge in edges:
        degree[edge.source_id] = degree.get(edge.source_id, 0) + 1
        degree[edge.target_id] = degree.get(edge.target_id, 0) + 1
    hubs = {node_id for node_id, count in degree.items() if count > MAX_NODE_EDGES}
    if not hubs:
        return edges, 0
    return [e for e in edges if e.source_id not in hubs and e.target_id not in hubs], len(hubs)


def _map_schemas(ws: "KosWorkspace") -> List[Tuple[str, str]]:
    """Return `[(pack_id, sql_schema)]` for the core pack plus every attached standard pack.

    `cn_rel` is the alias-bridge pack: it ships `cn_relations` / `cn_alias` and no
    `kos_nodes`, so it contributes relations but no 2D points and is skipped here.
    """
    with ws._lock:
        schemas: List[Tuple[str, str]] = [("core", "main")]
        for pack_id, info in ws._attached.items():
            if info.pack_kind == "standard" and info.node_count > 0:
                schemas.append((pack_id, info.db_alias))
    return sorted(schemas, key=lambda item: (item[0] != "core", item[0]))


def _prefer_full_scan(min_x: float, max_x: float, min_y: float, max_y: float) -> bool:
    """True when a plain `kos_nodes` scan beats the R*Tree index for this bbox.

    Small viewports are highly selective in the R*Tree (a zoomed box returns in ~1 ms),
    while a whole-map viewport matches nearly every row and then pays one `kos_nodes`
    index lookup per match — the dominant cost for the 275k-node packs.
    """
    width = min(max(max_x - min_x, 0.0), _WORLD_SPAN)
    height = min(max(max_y - min_y, 0.0), _WORLD_SPAN)
    return (width * height) / (_WORLD_SPAN * _WORLD_SPAN) >= _SCAN_AREA_FRACTION


def _tier_reachable(ws: "KosWorkspace", pack_id: str, tier: int) -> bool:
    """False when a pack is known to have no nodes in this LoD tier.

    Skipping is worth it for the big packs: `lcsh` populates only tiers 0 and 3, so half
    the per-tier queries would scan 275k rows to return nothing.
    """
    if pack_id == "core":
        return True
    with ws._lock:
        info = ws._attached.get(pack_id)
    if info is None or not info.tier_counts:
        return True
    return info.tier_counts.get(tier, 0) > 0


def query_viewport(
    ws: "KosWorkspace",
    bbox: Tuple[float, float, float, float],
    zoom_tier: int = 1,
    *,
    facets: Optional[Sequence[FacetType]] = None,
    limit: int = 2000,
    include_edges: bool = True,
) -> ViewportResponse:
    """Query frozen UMAP 2D coordinates via SQLite R*Tree (`kos_spatial`) + 4-level LoD.

    The viewport is the union of the core pack and every attached standard extension
    pack: mounting adds that pack's points and intra-pack edges to the same UMAP space,
    detaching removes them again. Every node carries `pack_id` so callers can tell the
    provenance layer apart.
    """
    min_x, min_y, max_x, max_y = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    if min_x > max_x:
        min_x, max_x = max_x, min_x
    if min_y > max_y:
        min_y, max_y = max_y, min_y
    zoom_tier = max(0, min(int(zoom_tier), 3))
    effective_limit = max(1, min(int(limit), MAX_VIEWPORT_LIMIT))

    facet_list = [f for f in (facets or ALL_FACETS) if f in ALL_FACETS]
    if not facet_list:
        facet_list = list(ALL_FACETS)
    facet_ph = ",".join("?" for _ in facet_list)

    with ws._lock:
        schemas = _map_schemas(ws)
        node_sql = _NODE_SCAN_SQL if _prefer_full_scan(min_x, max_x, min_y, max_y) else _NODE_SQL

        # Per-tier budget allocation. A plain `ORDER BY min_zoom_tier, info_content`
        # spends the whole budget on the shallow tiers before any deep node is reached
        # (core's T0-T2 alone are 3,336 nodes), so the T3 view and every mounted pack
        # whose nodes live in tier 3 would never be drawn. Each tier therefore gets a
        # share of the remaining budget, and within a tier the mounted packs take turns
        # so no single pack can crowd the others out.
        selected: List[Tuple[str, Any]] = []
        seen_node_ids: set = set()
        used = 0
        tier_count = zoom_tier + 1

        flat_tiers: Dict[str, Tuple[int, ...]] = {
            pack_id: ws.flat_ic_tiers(pack_id) for pack_id, _ in schemas
        }

        for tier_index, tier in enumerate(range(tier_count)):
            if used >= effective_limit:
                break
            # `quota` is a share of the remaining budget for the tier as a whole, not a
            # per-pack cap: `LIMIT quota` applies inside each pack query, so N mounted
            # packs used to hand the tier up to N * quota nodes. With ten packs tier 1
            # swallowed the whole budget and tier 3 never ran (T2 and T3 rendered the
            # same nodes, and lcsh/dila/periodo were invisible at every zoom).
            quota = max(1, (effective_limit - used) // (tier_count - tier_index))
            tier_stop = min(effective_limit, used + quota)

            per_pack: List[List[Tuple[str, Any]]] = []
            for pack_id, schema in schemas:
                if not _tier_reachable(ws, pack_id, tier):
                    continue
                # Skip the `ORDER BY` when the tier's `info_content` is constant: every
                # row ties, so the ordering cannot change which rows the budget keeps,
                # while SQLite still sorts the whole matched set. That sorter is what
                # made a full-map T3 viewport cost ~590 ms of node queries; on the packs
                # whose tier 3 has a single IC value (lcsh/dila/periodo/compendium/iscedf)
                # it was 100% waste. Tiers with a real IC spread keep the ordering.
                order_by = "" if tier in flat_tiers[pack_id] else "ORDER BY n.info_content DESC"
                fetched = ws._con.execute(
                    node_sql.format(schema=schema, facet_ph=facet_ph, order_by=order_by),
                    (min_x, max_x, min_y, max_y, tier, *facet_list, quota),
                ).fetchall()
                if fetched:
                    per_pack.append([(pack_id, row) for row in fetched])

            # Round-robin by per-pack rank inside this tier, deduplicating node ids: a
            # pack may re-ship nodes the core pack already embeds as bridge seeds (e.g.
            # `compendium` vs core's `comp:*` anchors) and node ids are the client graph key.
            rank = 0
            while used < tier_stop:
                progressed = False
                for candidates in per_pack:
                    if rank >= len(candidates):
                        continue
                    pack_id, row = candidates[rank]
                    progressed = True
                    node_id = str(row["node_id"])
                    if node_id in seen_node_ids:
                        continue
                    seen_node_ids.add(node_id)
                    selected.append((pack_id, row))
                    used += 1
                    if used >= tier_stop:
                        break
                if not progressed:
                    break
                rank += 1

        truncated = used >= effective_limit
        nodes = [ViewportNode(**{**dict(r), "pack_id": pack_id}) for pack_id, r in selected]

        edges: List[ViewportEdge] = []
        if include_edges and len(nodes) >= 2:
            # Fetch a bounded set of intra-viewport edges (prioritize bridge & parent
            # edges). Edges are queried per schema so an extension pack never scans the
            # core edge table and vice versa.
            node_ids_by_pack: Dict[str, List[str]] = {}
            for node in nodes[:1500]:
                node_ids_by_pack.setdefault(node.pack_id, []).append(node.node_id)

            seen_pairs: set = set()
            for pack_id, schema in schemas:
                node_ids = node_ids_by_pack.get(pack_id) or []
                if len(node_ids) < 2:
                    continue
                ph = ",".join("?" for _ in node_ids)
                edge_rows = ws._con.execute(
                    _EDGE_SQL.format(schema=schema, ph=ph),
                    (*node_ids, *node_ids, MAX_VIEWPORT_EDGES),
                ).fetchall()
                for er in edge_rows:
                    key = (er["source_id"], er["target_id"])
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    edges.append(ViewportEdge(**dict(er)))
                    if len(edges) >= MAX_VIEWPORT_EDGES:
                        break
                if len(edges) >= MAX_VIEWPORT_EDGES:
                    break

        edges, folded_hub_nodes = _fold_hub_edges(edges)

        return ViewportResponse(
            bbox=(min_x, max_x, min_y, max_y),
            zoom_tier=zoom_tier,
            total_returned=len(nodes),
            truncated=truncated,
            folded_hub_nodes=folded_hub_nodes,
            nodes=nodes,
            edges=edges,
        )


def get_map_partitions(ws: "KosWorkspace", facet: Optional[FacetType] = None) -> List[MapPartitionGeoJSON]:
    """Return frozen Voronoi partition GeoJSON polygons from `kos_map_partitions`.

    Partitions are unioned over the core pack and every attached standard extension
    pack. Extension `partition_id` values are namespaced (`<pack_id>:<id>`) so a pack
    cannot shadow a core partition that happens to reuse the same id.
    """
    if facet is not None and facet not in ALL_FACETS:
        raise ValueError(f"Invalid facet '{facet}'")

    where = "WHERE facet_type = ?" if facet is not None else ""
    params: Tuple[Any, ...] = (facet,) if facet is not None else ()

    with ws._lock:
        out: List[MapPartitionGeoJSON] = []
        for pack_id, schema in _map_schemas(ws):
            rows = ws._con.execute(
                _PARTITION_SQL.format(schema=schema, where=where),
                params,
            ).fetchall()

            for r in rows:
                parsed = json.loads(r["polygon_geojson"])
                if isinstance(parsed, dict) and "type" in parsed:
                    geom = parsed
                elif isinstance(parsed, list):
                    # L1 stores closed ring [[x, y], ...]; normalize to standard GeoJSON Polygon
                    ring = parsed
                    if ring and isinstance(ring[0], list) and ring[0] and isinstance(ring[0][0], (int, float)):
                        geom = {"type": "Polygon", "coordinates": [ring]}
                    else:
                        geom = {"type": "Polygon", "coordinates": ring}
                else:
                    geom = {"type": "Polygon", "coordinates": []}
                raw_id = str(r["partition_id"])
                # Some packs already namespace their partition ids; only add the prefix
                # when the id would otherwise be ambiguous with a core partition.
                partition_id = raw_id
                if pack_id != "core" and not raw_id.startswith(f"{pack_id}:"):
                    partition_id = f"{pack_id}:{raw_id}"
                out.append(
                    MapPartitionGeoJSON(
                        partition_id=partition_id,
                        pack_id=pack_id,
                        facet_type=r["facet_type"],
                        label_en=str(r["label_en"]),
                        label_zh=str(r["label_zh"]),
                        layout_version=str(r["layout_version"]),
                        centroid_x=float(r["centroid_x"]),
                        centroid_y=float(r["centroid_y"]),
                        min_x=float(r["min_x"]),
                        max_x=float(r["max_x"]),
                        min_y=float(r["min_y"]),
                        max_y=float(r["max_y"]),
                        node_count=int(r["node_count"]),
                        geometry=geom,
                    )
                )
        return out
