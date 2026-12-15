"""Pydantic data models for L3 DB III (personal_bridge.sqlite) and session importers."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from kos_engine.core.models import FacetCandidate, FacetType, LicenseBoundaryReport

# DB III session metadata key that records which regenerated reply produced the mount.
# Open WebUI writes the 1-based assistant-sibling ordinal (1 = first reply, 2 = first
# regenerated sibling, ...). Clients without a sibling concept leave it null, meaning
# "not applicable". It lives inside the JSON metadata so DB III schema stays additive.
REGENERATION_INDEX_KEY = "regeneration_index"

# DB III session metadata key that records the assistant message which produced the
# mount. Open WebUI edits a sent user message by creating a new user-message sibling
# branch, so the reply ordinal alone cannot tell branch changes apart. Clients that
# have no message identity leave it null.
ASSISTANT_MESSAGE_ID_KEY = "assistant_message_id"


class SessionInput(BaseModel):
    source_client: str = Field(..., description="Client identifier, e.g. 'open_webui', 'cherry_studio', 'cli'")
    external_session_id: str = Field(..., description="Original session/topic ID in source client")
    title: str = Field(..., description="Session title")
    content_text: str = Field("", description="Full or concatenated user/assistant text used for fingerprinting")
    excerpt: Optional[str] = None
    turn_count: int = 1
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class SessionRecord(BaseModel):
    session_uid: str
    source_client: str
    external_session_id: str
    content_sha256: str
    # Content-only fingerprint (independent of the title), added in schema 1.2.0.
    # Legacy rows created before the split keep NULL until their next full upsert.
    content_text_sha256: Optional[str] = None
    title: str
    # When the title was last written/changed (attach upsert or title-only sync).
    # NULL only for legacy rows that have not seen a title write since the migration.
    title_synced_at: Optional[str] = None
    excerpt: str
    turn_count: int
    created_at: str
    updated_at: str
    imported_at: str
    metadata: Dict[str, Any] = Field(default_factory=dict)
    mappings: List["FacetBinding"] = Field(default_factory=list)
    # Set when the owning client reports the source conversation as deleted
    # (`chat.deleted` in Open WebUI) or a reconcile pass proves it is gone.
    # A dangling session is kept for human review until it is purged.
    dangling_at: Optional[str] = None


class FacetBinding(BaseModel):
    facet_type: FacetType
    node_id: str
    pack_id: str = "core"
    canonical_label: str = ""
    breadcrumb_path: str = ""
    confidence: float = 1.0
    binding_source: Literal["user_attach", "auto_attach", "auto_propose", "import"] = "user_attach"
    attached_at: Optional[str] = None
    # Auto-attach audit only: why this node's breadcrumb matches the conversation. Not a
    # column of `bridge_mappings`; it is copied into the session metadata by the
    # orchestrator so a mount can be reviewed afterwards (BUG-15).
    review_reason: Optional[str] = None


class AttachProposal(BaseModel):
    query_text: str
    mode: str
    candidates_by_facet: Dict[FacetType, List[FacetCandidate]]
    license_boundary: LicenseBoundaryReport


class AttachConfirmRequest(BaseModel):
    session: SessionInput
    bindings: List[FacetBinding] = Field(..., min_length=1)


class AttachConfirmResponse(BaseModel):
    session: SessionRecord
    applied_bindings: List[FacetBinding]
    reconnected_by_fingerprint: bool = False
    license_boundary: LicenseBoundaryReport


class AutoAttachPrepareRequest(BaseModel):
    query_text: str = Field(..., min_length=1)
    mode: Literal["bm25", "vector", "hybrid"] = "hybrid"
    top_k_per_facet: int = Field(6, ge=1, le=20)
    ext_packs: Optional[List[str]] = None
    use_cn_alias_bridge: bool = False
    max_steps: int = Field(4, ge=1, le=8)
    include_l2_atlas: bool = False


class AutoAttachPrepareResponse(BaseModel):
    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    prewarm_counts: Dict[str, int] = Field(default_factory=dict)
    trace_event: str = ""
    license_boundary: LicenseBoundaryReport


class AutoAttachStepRequest(BaseModel):
    session: SessionInput
    assistant_message: Dict[str, Any]
    step: int = Field(1, ge=1, le=12)
    max_steps: int = Field(4, ge=1, le=8)
    ext_packs: Optional[List[str]] = None
    dry_run: bool = False


class AutoAttachStepResponse(BaseModel):
    status: Literal["continue", "committed", "failed"]
    tool_messages: List[Dict[str, Any]] = Field(default_factory=list)
    trace_events: List[str] = Field(default_factory=list)
    result: Optional[AttachConfirmResponse] = None
    planned_bindings: List[FacetBinding] = Field(default_factory=list)
    rationale: Optional[str] = None
    error: Optional[str] = None


class AutoAttachDirectRequest(BaseModel):
    session: SessionInput
    query_text: str = Field(..., min_length=1)
    mode: Literal["bm25", "vector", "hybrid"] = "hybrid"
    top_k_per_facet: int = Field(6, ge=1, le=20)
    ext_packs: Optional[List[str]] = None
    use_cn_alias_bridge: bool = False
    max_steps: int = Field(4, ge=1, le=8)
    include_l2_atlas: bool = False
    llm_base_url: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    llm_timeout_seconds: float = Field(45.0, ge=5.0, le=180.0)
    dry_run: bool = False


class AutoAttachDirectResponse(BaseModel):
    status: Literal["committed", "failed"]
    steps_used: int = 0
    elapsed_ms: float = 0.0
    trace_events: List[str] = Field(default_factory=list)
    result: Optional[AttachConfirmResponse] = None
    planned_bindings: List[FacetBinding] = Field(default_factory=list)
    rationale: Optional[str] = None
    error: Optional[str] = None


class NodeActivationRecord(BaseModel):
    node_id: str
    facet_type: FacetType
    pack_id: str
    canonical_label: str
    touch_count: int
    base_activation: float
    effective_activation: float
    last_touched_at: str
    half_life_days: float


class TopicCollection(BaseModel):
    collection_id: str
    anchor_node_id: str
    anchor_label: str
    facet_type: FacetType
    # Pack that supplied the anchor (`core` for the embedded L1 subset). When it is not in
    # the current mount set the anchor cannot be opened on the map — the UI says so.
    pack_id: str = "core"
    session_count: int
    effective_activation: float
    session_uids: List[str] = Field(default_factory=list)
    cooccurring_facets: Dict[str, List[str]] = Field(default_factory=dict)


class SerendipityEvidencePath(BaseModel):
    seed_node_id: str
    seed_label: str
    seed_session_title: Optional[str] = None
    relation_type: str
    hop: int
    weight: float
    polarity: int = 1
    pack_id: str = "core"


class SerendipityItem(BaseModel):
    target_node_id: str
    target_label: str
    target_facet_type: FacetType
    target_breadcrumb: str
    info_content: float
    map_x: float
    map_y: float
    score: float
    ucb_bonus: float
    reactivation_score: float
    longitudinal_delta: bool = False
    rationale: str
    evidence_paths: List[SerendipityEvidencePath] = Field(default_factory=list)
    license_spdx: str = ""
    dist_tier: str = "dist_core"


class SerendipityBriefing(BaseModel):
    briefing_id: str
    generated_at: str
    seed_node_count: int
    items: List[SerendipityItem] = Field(default_factory=list)
    license_boundary: LicenseBoundaryReport
    markdown: str


class ImportPreviewItem(BaseModel):
    external_session_id: str
    title: str
    turn_count: int
    content_sha256: str
    status: Literal["new", "update", "skip_duplicate", "skip_private"]
    reason: Optional[str] = None


class ImportResult(BaseModel):
    receipt_id: Optional[str] = None
    source_client: str
    dry_run: bool
    total_seen: int
    inserted_count: int
    updated_count: int
    skipped_count: int
    private_filtered_count: int = 0
    items: List[ImportPreviewItem] = Field(default_factory=list)
