"""Typed data models for L2 Adapter Contract v1.0."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

FacetType = Literal["DOMAIN", "ACTIVITY", "PROCESS", "ARTIFACT", "STANCE"]
ALL_FACETS: Tuple[FacetType, ...] = ("DOMAIN", "ACTIVITY", "PROCESS", "ARTIFACT", "STANCE")

# Extension packs are discovered from the extension directory at runtime: any
# structurally valid `<pack_id>.sqlite` next to the core is mountable, so a pack built
# locally needs no engine release and no entry in a source-code list. A pack may be
# self-described through `kos_meta` (`pack_label_zh`/`pack_label_en`); packs without it
# are shown by their id.

DistTier = Literal["dist_core", "dist_ext_permissive", "dist_ext_sa", "local_only"]
RetrievalMode = Literal["bm25", "vector", "hybrid"]
TraversalDirection = Literal["out", "in", "both"]
TaxonomyTopology = Literal["tree", "flat_pool", "broader_dag", "small_enum"]
TaxonomyChildMode = Literal["auto", "parent_id", "broader"]
TaxonomySortBy = Literal["info_content", "label", "node_id"]

DEFAULT_TRAVERSAL_RELATIONS: Tuple[str, ...] = (
    "oa:cooccur",
    "skos:related",
    "skos:closeMatch",
    "skos:exactMatch",
    "skos:broader",
    "skos:narrower",
    "esco:essentialSkill",
    "onet:task_of",
    "cn:HasPrerequisite",
    "cn:HasSubevent",
    "cn:UsedFor",
    "cn:CapableOf",
)


class ProvenanceInfo(BaseModel):
    source_id: str
    source_name: str
    version: str
    license_spdx: str
    dist_tier: str
    attribution_text: str
    homepage_url: Optional[str] = None
    notes: Optional[str] = None
    pack_id: str = "core"


class LicenseBoundaryReport(BaseModel):
    checked_node_count: int = 0
    checked_packs: List[str] = Field(default_factory=list)
    sources: List[ProvenanceInfo] = Field(default_factory=list)
    share_alike_triggered: bool = False
    local_only_triggered: bool = False
    required_notices: List[str] = Field(default_factory=list)
    summary: str = ""


class KosMetaManifest(BaseModel):
    schema_version: str
    embedding_model: str
    embedding_version: str
    embedding_dim: int
    embedding_quant: str
    layout_version: str
    build_profile: str
    built_at: Optional[str] = None
    packed_at: Optional[str] = None
    core_node_count: int = 0
    # Concept nodes reachable through the current mount set: core + every attached
    # *standard* pack. `core_node_count` deliberately stays core-only (it is the handshake
    # for one file); the map badge must not keep reporting 84,552 after 10 packs are mounted.
    mounted_node_count: int = 0
    # Alias rows of mounted bridge packs (`cn_rel`): searchable strings, not concept nodes,
    # so they are counted here instead of inflating `mounted_node_count`.
    mounted_alias_count: int = 0
    active_packages: List[str] = Field(default_factory=list)
    sha256_verified: Optional[bool] = None
    raw_meta: Dict[str, str] = Field(default_factory=dict)


class AttachedPackInfo(BaseModel):
    pack_id: str
    db_alias: str
    file_path: str
    pack_kind: Literal["standard", "cn_rel"]
    # Reader-facing name the pack carries in its own `kos_meta` (`pack_label_zh`/
    # `pack_label_en`). Packs that do not describe themselves stay `None` and are shown by
    # their id -- never by an invented name.
    display_name: Optional[str] = None
    node_count: int = 0
    embedding_count: int = 0
    edge_count: int = 0
    has_embeddings: bool = False
    license_spdx_list: List[str] = Field(default_factory=list)
    dist_tiers: List[str] = Field(default_factory=list)
    share_alike: bool = False
    local_only: bool = False
    # LoD tier -> node count, measured once at attach so the viewport can skip tiers a
    # pack does not populate (e.g. `lcsh` is 275k nodes but only tier 0 and 3).
    tier_counts: Dict[int, int] = Field(default_factory=dict)
    # LoD tiers whose `info_content` has a single value across every node of the pack.
    # Sorting such a tier by `info_content` cannot change the result, and the sort is the
    # only expensive part of a whole-map viewport (lcsh T3: 275k rows, one IC value,
    # +170 ms of sorter for nothing).
    tier_ic_flat: List[int] = Field(default_factory=list)


class FacetCandidate(BaseModel):
    node_id: str
    facet_type: FacetType
    canonical_label_en: Optional[str] = None
    canonical_label_zh: Optional[str] = None
    label_zh_status: str = "missing"
    breadcrumb_path: str
    definition_summary: Optional[str] = None
    info_content: float = 1.0
    map_x: float = 0.0
    map_y: float = 0.0
    min_zoom_tier: int = 2
    source_id: str
    license_spdx: str
    dist_tier: str
    pack_id: str = "core"
    bm25_score: Optional[float] = None
    cosine_score: Optional[float] = None
    z_score: Optional[float] = None
    fused_score: float = 0.0
    matched_via: List[str] = Field(default_factory=list)


class AeiDistribution(BaseModel):
    axis_type: str
    axis_key: str
    axis_label: Optional[str] = None
    geography: str = "GLOBAL"
    release_version: str
    directive_pct: float
    feedback_loop_pct: float
    task_iteration_pct: float
    learning_pct: float
    validation_pct: float
    none_pct: float
    total_pct: float
    source_id: str


class BreadcrumbNode(BaseModel):
    node_id: str
    facet_type: FacetType
    canonical_label_en: Optional[str] = None
    canonical_label_zh: Optional[str] = None
    depth: int
    is_root: bool
    info_content: float
    source_id: str


class NeighborEdge(BaseModel):
    source_id: str
    target_id: str
    neighbor_id: str
    direction: Literal["out", "in"]
    relation_type: str
    weight: float
    polarity: int = 1
    provenance_source_id: str
    pack_id: str = "core"
    neighbor_label_en: Optional[str] = None
    neighbor_label_zh: Optional[str] = None
    neighbor_facet_type: Optional[FacetType] = None
    neighbor_breadcrumb: Optional[str] = None
    neighbor_info_content: float = 1.0
    neighbor_is_root: bool = False
    license_spdx: str = ""
    dist_tier: str = "dist_core"
    evidence: Optional[Dict[str, Any]] = None


class TraversalNode(BaseModel):
    node_id: str
    facet_type: Optional[FacetType] = None
    canonical_label_en: Optional[str] = None
    canonical_label_zh: Optional[str] = None
    breadcrumb_path: str = ""
    info_content: float = 1.0
    is_root: bool = False
    hop: int = 0
    map_x: float = 0.0
    map_y: float = 0.0
    source_id: str = ""
    license_spdx: str = ""
    dist_tier: str = "dist_core"
    pack_id: str = "core"


class TraversalEdge(BaseModel):
    source_id: str
    target_id: str
    relation_type: str
    weight: float
    polarity: int = 1
    hop: int = 1
    provenance_source_id: str
    pack_id: str = "core"
    license_spdx: str = ""
    dist_tier: str = "dist_core"


class TraversalSubgraph(BaseModel):
    seed_node_ids: List[str]
    max_hops: int
    include_negative: bool
    min_info_content: float
    exclude_roots: bool
    nodes: List[TraversalNode] = Field(default_factory=list)
    edges: List[TraversalEdge] = Field(default_factory=list)
    license_boundary: LicenseBoundaryReport = Field(default_factory=LicenseBoundaryReport)


class ViewportNode(BaseModel):
    node_id: str
    spatial_id: int
    facet_type: FacetType
    canonical_label_en: Optional[str] = None
    canonical_label_zh: Optional[str] = None
    breadcrumb_path: str
    info_content: float
    map_x: float
    map_y: float
    domain_partition_id: str
    min_zoom_tier: int
    source_id: str
    license_spdx: str
    dist_tier: str
    pack_id: str = "core"


class ViewportEdge(BaseModel):
    source_id: str
    target_id: str
    relation_type: str
    weight: float
    polarity: int = 1


class ViewportResponse(BaseModel):
    bbox: Tuple[float, float, float, float]
    zoom_tier: int
    total_returned: int
    truncated: bool
    # Nodes whose incident edges were left out of `edges` because they draw more than
    # `MAX_NODE_EDGES` neighbours in this viewport (see `spatial._fold_hub_edges`). The
    # node stays as a point; only the fan collapses. Reported so the UI can explain why
    # the edge count is lower than the node count suggests.
    folded_hub_nodes: int = 0
    nodes: List[ViewportNode] = Field(default_factory=list)
    edges: List[ViewportEdge] = Field(default_factory=list)


class MapPartitionGeoJSON(BaseModel):
    partition_id: str
    pack_id: str = "core"
    facet_type: FacetType
    label_en: str
    label_zh: Optional[str] = None
    layout_version: str
    centroid_x: float
    centroid_y: float
    min_x: float
    max_x: float
    min_y: float
    max_y: float
    node_count: int
    geometry: Dict[str, Any]


class TaxonomyNodeSummary(BaseModel):
    node_id: str
    facet_type: FacetType
    pack_id: str = "core"
    source_id: str = ""
    canonical_label_en: Optional[str] = None
    canonical_label_zh: Optional[str] = None
    depth: int = 0
    is_root: bool = False
    info_content: float = 1.0
    breadcrumb_path: str = ""
    child_count: int = 0
    is_leaf: bool = True
    license_spdx: str = ""
    dist_tier: str = "dist_core"
    children: List["TaxonomyNodeSummary"] = Field(default_factory=list)


class TaxonomyPackSection(BaseModel):
    pack_id: str
    pack_label: str
    source_id: str
    facet_type: FacetType
    topology: TaxonomyTopology
    total_nodes: int
    has_embeddings: bool = True
    max_depth: int = 0
    navigation_hint: str = ""
    roots: List[TaxonomyNodeSummary] = Field(default_factory=list)


class TaxonomyAtlasResponse(BaseModel):
    active_packages: List[str] = Field(default_factory=list)
    facets_included: List[FacetType] = Field(default_factory=list)
    sections: List[TaxonomyPackSection] = Field(default_factory=list)
    license_boundary: LicenseBoundaryReport = Field(default_factory=LicenseBoundaryReport)


class TaxonomyChildrenResponse(BaseModel):
    parent_node: TaxonomyNodeSummary
    mode: TaxonomyChildMode = "auto"
    effective_mode: Literal["parent_id", "broader"] = "parent_id"
    total_children: int = 0
    offset: int = 0
    limit: int = 50
    has_more: bool = False
    sort_by: TaxonomySortBy = "info_content"
    label_min: Optional[str] = None
    label_max: Optional[str] = None
    children: List[TaxonomyNodeSummary] = Field(default_factory=list)
    license_boundary: LicenseBoundaryReport = Field(default_factory=LicenseBoundaryReport)


class SubtreeSearchMatch(BaseModel):
    node: TaxonomyNodeSummary
    relative_depth: int
    match_score: float = 0.0


class TaxonomySubtreeResponse(BaseModel):
    root_node: TaxonomyNodeSummary
    query_text: Optional[str] = None
    mode: TaxonomyChildMode = "auto"
    effective_mode: Literal["parent_id", "broader"] = "parent_id"
    max_depth: int = 3
    leaves_only: bool = False
    visited_count: int = 0
    truncated: bool = False
    matches: List[SubtreeSearchMatch] = Field(default_factory=list)
    license_boundary: LicenseBoundaryReport = Field(default_factory=LicenseBoundaryReport)
