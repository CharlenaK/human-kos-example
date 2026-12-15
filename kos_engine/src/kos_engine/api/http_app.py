"""FastAPI Local HTTP / Viewport API + static 2D Knowledge World Map host."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from kos_engine.bridge.attach import confirm_attach, propose_attach
from kos_engine.bridge.auto_attach import (
    execute_auto_attach_step,
    prepare_auto_attach,
    run_auto_attach,
)
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.bridge.importers.cherry_studio import import_cherry_studio_backup
from kos_engine.bridge.importers.open_webui import import_open_webui_export
from kos_engine.bridge.models import (
    AttachConfirmRequest,
    AutoAttachDirectRequest,
    AutoAttachPrepareRequest,
    AutoAttachStepRequest,
)
from kos_engine.bridge.serendipity import compute_topic_collections, generate_serendipity_briefing
from kos_engine.config import save_engine_settings
from kos_engine.core.models import (
    ALL_FACETS,
    FacetType,
    RetrievalMode,
    TaxonomyChildMode,
    TaxonomySortBy,
)
from kos_engine.core.workspace import KosWorkspace


class _WorkspaceSlot:
    """Mutable handle around the read-only L1 workspace so it can be rebound at runtime.

    `create_app()` closes over this slot instead of the workspace itself: every route keeps
    calling `workspace.<method>()` and always reaches the currently bound database. Swapping
    is O(1); the previous handle is closed afterwards, so a request already in flight during a
    user-initiated rebind may observe one closed-database error (the page reloads right after).
    """

    def __init__(self, workspace: KosWorkspace) -> None:
        self._workspace = workspace
        self._swap_lock = threading.Lock()

    def get(self) -> KosWorkspace:
        return self._workspace

    def swap(self, new_workspace: KosWorkspace) -> KosWorkspace:
        with self._swap_lock:
            previous = self._workspace
            self._workspace = new_workspace
        return previous

    def __getattr__(self, name: str) -> Any:
        return getattr(self._workspace, name)


class ExtensionRequest(BaseModel):
    pack_id: str


class RebindCoreRequest(BaseModel):
    core_path: str = Field(..., min_length=1, description="Absolute path to human_kos_core.sqlite")
    ext_dir: Optional[str] = Field(
        None,
        description="Optional human_kos_ext directory; defaults to a sibling of the new core file",
    )
    allow_local_only: bool = Field(False, description="Explicitly allow local_only sources in the new core")
    persist: bool = Field(True, description="Remember this path across engine restarts")


class FacetSearchRequest(BaseModel):
    query_text: str
    facet: FacetType
    mode: RetrievalMode = "hybrid"
    top_k: int = Field(20, ge=1, le=200)
    ext_packs: Optional[List[str]] = None
    use_cn_alias_bridge: bool = False
    zscore_normalize: bool = True


class AllFacetsSearchRequest(BaseModel):
    query_text: str
    facets: List[FacetType] = Field(default_factory=lambda: list(ALL_FACETS))
    mode: RetrievalMode = "hybrid"
    top_k: int = Field(8, ge=1, le=100)
    ext_packs: Optional[List[str]] = None
    use_cn_alias_bridge: bool = False
    zscore_normalize: bool = True


class TraverseRequest(BaseModel):
    seed_node_ids: List[str] = Field(..., min_length=1)
    max_hops: int = Field(2, ge=1, le=4)
    relations: Optional[List[str]] = None
    include_negative: bool = False
    min_ic: float = 1.5
    exclude_roots: bool = True
    max_nodes: int = Field(80, ge=5, le=500)
    cross_field_only: bool = False
    ext_packs: Optional[List[str]] = None


class ProvenanceInspectRequest(BaseModel):
    node_ids: Optional[List[str]] = None
    pack_ids: Optional[List[str]] = None


class SubtreeSearchRequest(BaseModel):
    root_node_id: str
    query_text: Optional[str] = None
    mode: TaxonomyChildMode = "auto"
    max_depth: int = Field(3, ge=1, le=6)
    leaves_only: bool = False
    min_ic: float = 0.0
    limit: int = Field(30, ge=1, le=100)
    max_visited: int = Field(1500, ge=50, le=5000)
    ext_packs: Optional[List[str]] = None


class AttachProposeRequest(BaseModel):
    query_text: str
    mode: RetrievalMode = "hybrid"
    top_k_per_facet: int = Field(6, ge=1, le=30)
    ext_packs: Optional[List[str]] = None
    use_cn_alias_bridge: bool = False


class SerendipityRequest(BaseModel):
    seed_node_ids: Optional[List[str]] = None
    max_hops: int = Field(2, ge=1, le=3)
    min_ic: float = 1.5
    top_k: int = Field(8, ge=1, le=30)
    ext_packs: Optional[List[str]] = None
    persist: bool = True


class OpenWebUIImportRequest(BaseModel):
    payload: Optional[Union[List[Dict[str, Any]], Dict[str, Any]]] = None
    export_path: Optional[str] = None
    dry_run: bool = True


class CherryStudioImportRequest(BaseModel):
    backup_path: str = Field(..., description="Explicit path to a Cherry Studio .sqlite/.db or .json backup file")
    dry_run: bool = True
    filter_secrets: bool = True


class BridgeSessionRefsRequest(BaseModel):
    source_client: str = Field(..., description="Client identifier, e.g. 'open_webui'")
    external_session_ids: List[str] = Field(..., min_length=1)


class BridgePurgeRequest(BaseModel):
    source_client: Optional[str] = None
    reclaim_activation: bool = False


class BridgeExpireUnlistedRequest(BaseModel):
    source_client: str = Field(..., description="Client identifier, e.g. 'open_webui'")
    ttl_days: float = Field(
        30.0,
        ge=0.0,
        le=3650.0,
        description="Age at which an unlistable session is marked for review; 0 disables the pass",
    )
    external_id_prefixes: List[str] = Field(
        default_factory=list,
        description="Client-side id prefixes that the host can never list; empty = temporary:/local:",
    )


class BridgeReconcileRequest(BaseModel):
    source_client: str
    known_external_ids: List[str] = Field(default_factory=list)
    mark_dangling: bool = True
    commit: bool = False
    reclaim_activation: bool = False


class BridgeTitleSyncItem(BaseModel):
    session_uid: Optional[str] = None
    external_session_id: Optional[str] = None
    title: str = ""


class BridgeTitleSyncRequest(BaseModel):
    source_client: str = Field(..., description="Client identifier, e.g. 'open_webui'")
    items: List[BridgeTitleSyncItem] = Field(default_factory=list, max_length=5000)


def _fallback_map_html() -> str:
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
        "<title>Human KOS 2D World Map</title></head>"
        "<body style='font-family:sans-serif;padding:24px'>"
        "<h2>Human KOS 2D World Map</h2>"
        "<p>Map frontend static bundle has not been built yet. Run <code>pnpm build</code> inside <code>kos_engine/web</code>.</p>"
        "</body></html>"
    )


def create_app(
    workspace: KosWorkspace,
    bridge_db: PersonalBridgeDB,
    *,
    static_map_dir: Optional[Path] = None,
    settings_path: Optional[Path] = None,
    on_rebind: Optional[Callable[[Path, Optional[Path], bool], None]] = None,
) -> FastAPI:
    # Routes below keep using the name `workspace`; the slot lets
    # POST /v1/engine/rebind-core point them at another core database without rebuilding
    # the FastAPI app or restarting the process.
    workspace = _WorkspaceSlot(workspace)
    app = FastAPI(
        title="kos-engine Local API",
        version="0.1.0",
        description="Client-agnostic L2 Adapter Contract v1.0 HTTP/Viewport API and L3 DB III manager.",
    )
    app.state.workspace_slot = workspace
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        # The collection list is capped for display; the untouched anchor count rides in a
        # response header so clients can say "showing N of M" instead of hiding the rest.
        expose_headers=["X-KOS-Total-Anchors"],
    )

    map_dir = static_map_dir or (Path(__file__).resolve().parent.parent / "static" / "map")

    @app.get("/", include_in_schema=False)
    def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/map")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon_empty() -> Response:
        return Response(status_code=204)

    @app.get("/health")
    def health() -> Dict[str, Any]:
        meta = workspace.get_meta()
        return {
            "status": "ok",
            "schema_version": meta.schema_version,
            "layout_version": meta.layout_version,
            "embedding_version": meta.embedding_version,
            "active_packages": meta.active_packages,
            "encoder_available": workspace.encoder.available,
            "bridge_stats": bridge_db.get_stats(),
        }

    @app.get("/v1/meta")
    def get_meta() -> Dict[str, Any]:
        meta = workspace.get_meta()
        available = workspace.list_available_extensions()
        return {
            "meta": meta.model_dump(),
            "available_extensions": available,
            "attached_extensions": {k: v.model_dump() for k, v in workspace.get_attached_packs().items()},
            # Pack ids are storage keys; every reader-facing surface renders these instead.
            "extension_labels": workspace.get_pack_labels(),
            # The map's "rebind core" control pre-fills from these paths.
            "core_path": str(workspace.core_path),
            "ext_dir": str(workspace.ext_dir) if workspace.ext_dir else None,
        }

    @app.get("/v1/engine/workspace")
    def api_engine_workspace() -> Dict[str, Any]:
        current = workspace.get()
        return {
            "core_path": str(current.core_path),
            "ext_dir": str(current.ext_dir) if current.ext_dir else None,
            "active_packages": current.active_packages,
            "settings_path": str(settings_path) if settings_path is not None else None,
        }

    @app.post("/v1/engine/rebind-core")
    def api_rebind_core(req: RebindCoreRequest) -> Dict[str, Any]:
        """Rebind DB II at runtime, optionally persisting the path for the next restart.

        Validation is the same handshake used at startup (schema major, `local_only`
        gate, real `kos_nodes` table), so a wrong or non-KOS sqlite is rejected without
        disturbing the currently bound database.
        """
        candidate = Path(req.core_path).expanduser()
        if not candidate.is_file():
            raise HTTPException(status_code=400, detail=f"核心库文件不存在：{candidate}")
        if candidate.suffix.lower() not in (".sqlite", ".db"):
            raise HTTPException(status_code=400, detail="核心库必须是 .sqlite/.db 文件")

        ext_candidate = (
            Path(req.ext_dir).expanduser() if req.ext_dir else (candidate.parent / "human_kos_ext")
        )
        ext_dir = ext_candidate if ext_candidate.is_dir() else None
        current = workspace.get()
        try:
            new_workspace = KosWorkspace.open_workspace(
                candidate,
                ext_dir,
                model_dir=current.encoder.model_dir,
                allow_local_only=req.allow_local_only,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无法打开核心库：{exc}") from exc

        previous = workspace.swap(new_workspace)
        try:
            previous.close()
        except Exception:
            pass  # the new workspace is already live; a stale close failure is not fatal

        persisted = False
        persist_error: Optional[str] = None
        if req.persist and settings_path is not None:
            try:
                save_engine_settings(
                    settings_path,
                    core_path=new_workspace.core_path,
                    ext_dir=new_workspace.ext_dir,
                )
                persisted = True
            except Exception as exc:
                persist_error = str(exc)

        # Publish the live binding so an already-running MCP role follows the
        # serve role even when the two were started as separate processes.
        runtime_binding_updated: Optional[bool] = None
        runtime_binding_error: Optional[str] = None
        if on_rebind is not None:
            try:
                on_rebind(new_workspace.core_path, new_workspace.ext_dir, req.allow_local_only)
                runtime_binding_updated = True
            except Exception as exc:
                runtime_binding_updated = False
                runtime_binding_error = str(exc)

        meta = workspace.get_meta()
        return {
            "ok": True,
            "core_path": str(new_workspace.core_path),
            "ext_dir": str(new_workspace.ext_dir) if new_workspace.ext_dir else None,
            "persisted": persisted,
            "persist_error": persist_error,
            "runtime_binding_updated": runtime_binding_updated,
            "runtime_binding_error": runtime_binding_error,
            "meta": meta.model_dump(),
        }

    @app.post("/v1/extensions/attach")
    def attach_extension(req: ExtensionRequest) -> Dict[str, Any]:
        try:
            info = workspace.attach_extension(req.pack_id)
            return info.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/extensions/detach")
    def detach_extension(req: ExtensionRequest) -> Dict[str, Any]:
        workspace.detach_extension(req.pack_id)
        return {"detached": req.pack_id, "active_packages": workspace.active_packages}

    @app.post("/v1/search/facet")
    def api_search_facet(req: FacetSearchRequest) -> Dict[str, Any]:
        try:
            cands = workspace.search_facet(
                query_text=req.query_text,
                facet=req.facet,
                mode=req.mode,
                top_k=req.top_k,
                ext_packs=req.ext_packs,
                use_cn_alias_bridge=req.use_cn_alias_bridge,
                zscore_normalize=req.zscore_normalize,
            )
            packs = sorted({c.pack_id for c in cands} | {"core"})
            boundary = workspace.inspect_license_boundary(
                node_ids=[c.node_id for c in cands],
                pack_ids=packs,
            )
            return {
                "facet": req.facet,
                "mode": req.mode,
                "count": len(cands),
                "candidates": [c.model_dump() for c in cands],
                "license_boundary": boundary.model_dump(),
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/search/all")
    def api_search_all(req: AllFacetsSearchRequest) -> Dict[str, Any]:
        try:
            by_facet = workspace.search_all_facets(
                query_text=req.query_text,
                facets=req.facets,
                mode=req.mode,
                top_k=req.top_k,
                ext_packs=req.ext_packs,
                use_cn_alias_bridge=req.use_cn_alias_bridge,
                zscore_normalize=req.zscore_normalize,
            )
            all_ids = [c.node_id for cands in by_facet.values() for c in cands]
            packs = sorted({c.pack_id for cands in by_facet.values() for c in cands} | {"core"})
            boundary = workspace.inspect_license_boundary(node_ids=all_ids, pack_ids=packs)
            return {
                "query_text": req.query_text,
                "mode": req.mode,
                "results": {f: [c.model_dump() for c in cands] for f, cands in by_facet.items()},
                "license_boundary": boundary.model_dump(),
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/aei/{axis_type}")
    def api_list_aei(axis_type: str, limit: int = Query(20, ge=1, le=200)) -> List[Dict[str, Any]]:
        return [d.model_dump() for d in workspace.list_aei_calibration(axis_type=axis_type, limit=limit)]

    @app.get("/v1/aei/{axis_type}/{axis_key}")
    def api_get_aei(axis_type: str, axis_key: str) -> Dict[str, Any]:
        item = workspace.get_aei_calibration(axis_type=axis_type, axis_key=axis_key)
        if item is None:
            raise HTTPException(status_code=404, detail="AEI calibration key not found")
        return item.model_dump()

    @app.get("/v1/nodes/{node_id:path}")
    def api_get_node(
        node_id: str,
        include_negative: bool = Query(False),
        min_ic: float = Query(1.5),
        neighbor_limit: int = Query(25, ge=1, le=100),
    ) -> Dict[str, Any]:
        node = workspace.get_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
        ancestry = workspace.get_ancestry(node_id)
        neighbors = workspace.get_neighbors(
            node_id,
            polarity="all" if include_negative else 1,
            min_ic=min_ic,
            exclude_roots=True,
            limit=neighbor_limit,
        )
        boundary = workspace.inspect_license_boundary(
            node_ids=[node_id, *[n.neighbor_id for n in neighbors]],
            pack_ids=sorted({node.get("pack_id", "core"), *[n.pack_id for n in neighbors]}),
        )
        return {
            "node": node,
            "ancestry": [a.model_dump() for a in ancestry],
            "neighbors": [n.model_dump() for n in neighbors],
            "license_boundary": boundary.model_dump(),
        }

    @app.post("/v1/traverse")
    def api_traverse(req: TraverseRequest) -> Dict[str, Any]:
        try:
            subgraph = workspace.traverse_multi_hop(
                seed_node_ids=req.seed_node_ids,
                max_hops=req.max_hops,
                relations=req.relations,
                include_negative=req.include_negative,
                min_ic=req.min_ic,
                exclude_roots=req.exclude_roots,
                max_nodes=req.max_nodes,
                cross_field_only=req.cross_field_only,
                ext_packs=req.ext_packs,
            )
            return subgraph.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/taxonomy/atlas")
    def api_taxonomy_atlas(
        facet: Optional[FacetType] = Query(None),
        ext_packs: Optional[str] = Query(None, description="Comma-separated extension pack ids"),
        include_l2: bool = Query(True),
        max_l1_per_root: int = Query(12, ge=1, le=50),
        max_l2_per_l1: int = Query(6, ge=1, le=20),
    ) -> Dict[str, Any]:
        try:
            packs = [p.strip() for p in ext_packs.split(",") if p.strip()] if ext_packs else None
            atlas = workspace.get_taxonomy_atlas(
                facet=facet,
                ext_packs=packs,
                max_l1_per_root=max_l1_per_root,
                max_l2_per_l1=max_l2_per_l1,
                include_l2=include_l2,
            )
            return atlas.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/taxonomy/children/{node_id:path}")
    def api_taxonomy_children(
        node_id: str,
        mode: TaxonomyChildMode = Query("auto"),
        sort_by: TaxonomySortBy = Query("info_content"),
        label_min: Optional[str] = Query(None),
        label_max: Optional[str] = Query(None),
        facet: Optional[FacetType] = Query(None),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        ext_packs: Optional[str] = Query(None, description="Comma-separated extension pack ids"),
    ) -> Dict[str, Any]:
        try:
            packs = [p.strip() for p in ext_packs.split(",") if p.strip()] if ext_packs else None
            res = workspace.list_children(
                node_id,
                mode=mode,
                sort_by=sort_by,
                label_min=label_min,
                label_max=label_max,
                facet=facet,
                offset=offset,
                limit=limit,
                ext_packs=packs,
            )
            return res.model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/taxonomy/search-subtree")
    def api_taxonomy_search_subtree(req: SubtreeSearchRequest) -> Dict[str, Any]:
        try:
            res = workspace.search_subtree(
                req.root_node_id,
                query_text=req.query_text,
                mode=req.mode,
                max_depth=req.max_depth,
                leaves_only=req.leaves_only,
                min_ic=req.min_ic,
                limit=req.limit,
                max_visited=req.max_visited,
                ext_packs=req.ext_packs,
            )
            return res.model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/provenance/inspect")
    def api_provenance(req: ProvenanceInspectRequest) -> Dict[str, Any]:
        try:
            report = workspace.inspect_license_boundary(node_ids=req.node_ids, pack_ids=req.pack_ids)
            return report.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/viewport")
    def api_viewport(
        min_x: float = Query(0.0),
        min_y: float = Query(0.0),
        max_x: float = Query(10000.0),
        max_y: float = Query(10000.0),
        zoom_tier: int = Query(1, ge=0, le=3),
        facets: Optional[str] = Query(None, description="Comma-separated facet_types"),
        limit: int = Query(2000, ge=1, le=5000),
        include_edges: bool = Query(True),
    ) -> Dict[str, Any]:
        facet_list: Optional[List[FacetType]] = None
        if facets:
            facet_list = [f.strip().upper() for f in facets.split(",") if f.strip().upper() in ALL_FACETS]  # type: ignore[misc]
        vp = workspace.query_viewport(
            bbox=(min_x, min_y, max_x, max_y),
            zoom_tier=zoom_tier,
            facets=facet_list,
            limit=limit,
            include_edges=include_edges,
        )
        return vp.model_dump()

    @app.get("/v1/partitions")
    def api_partitions(facet: Optional[FacetType] = Query(None)) -> List[Dict[str, Any]]:
        return [p.model_dump() for p in workspace.get_map_partitions(facet=facet)]

    # ---- L3 DB III Bridge Endpoints ----

    @app.post("/v1/bridge/attach/propose")
    def api_attach_propose(req: AttachProposeRequest) -> Dict[str, Any]:
        proposal = propose_attach(
            workspace,
            query_text=req.query_text,
            mode=req.mode,
            top_k_per_facet=req.top_k_per_facet,
            ext_packs=req.ext_packs,
            use_cn_alias_bridge=req.use_cn_alias_bridge,
        )
        return proposal.model_dump()

    @app.post("/v1/bridge/attach/confirm")
    def api_attach_confirm(req: AttachConfirmRequest) -> Dict[str, Any]:
        try:
            res = confirm_attach(workspace, bridge_db, req)
            return res.model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/bridge/attach/auto/prepare")
    def api_attach_auto_prepare(req: AutoAttachPrepareRequest) -> Dict[str, Any]:
        try:
            res = prepare_auto_attach(workspace, req)
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/bridge/attach/auto/step")
    def api_attach_auto_step(req: AutoAttachStepRequest) -> Dict[str, Any]:
        try:
            res = execute_auto_attach_step(workspace, bridge_db, req)
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/bridge/attach/auto")
    async def api_attach_auto(req: AutoAttachDirectRequest) -> Dict[str, Any]:
        res = await run_auto_attach(workspace, bridge_db, req)
        return res.model_dump()

    @app.get("/v1/bridge/sessions")
    def api_bridge_sessions(
        limit: int = Query(50, ge=1, le=500),
        source_client: Optional[str] = Query(None),
    ) -> List[Dict[str, Any]]:
        return [s.model_dump() for s in bridge_db.list_sessions(limit=limit, source_client=source_client)]

    @app.get("/v1/bridge/sessions/title-index")
    def api_bridge_session_title_index(
        source_client: str = Query(..., description="Client identifier, e.g. 'open_webui'")
    ) -> Dict[str, Any]:
        try:
            entries = bridge_db.list_session_title_index(source_client)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"source_client": source_client, "total": len(entries), "items": entries}

    @app.post("/v1/bridge/sessions/title-sync")
    def api_bridge_session_title_sync(req: BridgeTitleSyncRequest) -> Dict[str, Any]:
        try:
            return bridge_db.sync_session_titles(
                req.source_client,
                [item.model_dump() for item in req.items],
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/bridge/sessions/by-external")
    def api_bridge_session_by_external(
        source_client: str = Query(..., description="Client identifier, e.g. 'open_webui'"),
        external_session_id: str = Query(..., description="Client-side conversation id"),
    ) -> Optional[Dict[str, Any]]:
        session = bridge_db.get_session_by_external(source_client, external_session_id)
        return session.model_dump() if session is not None else None

    @app.get("/v1/bridge/sessions/dangling")
    def api_bridge_dangling_sessions(
        source_client: Optional[str] = Query(None),
        limit: int = Query(200, ge=1, le=500),
    ) -> List[Dict[str, Any]]:
        return [
            s.model_dump()
            for s in bridge_db.list_dangling_sessions(source_client=source_client, limit=limit)
        ]

    # Declared before `/v1/bridge/sessions/{session_uid}` so the literal path wins.
    @app.delete("/v1/bridge/sessions/by-external")
    def api_bridge_delete_by_external(
        source_client: str = Query(..., description="Client identifier, e.g. 'open_webui'"),
        external_session_id: str = Query(..., description="Client-side conversation id"),
        reclaim_activation: bool = Query(False),
    ) -> Dict[str, Any]:
        return bridge_db.delete_session_by_external(
            source_client,
            external_session_id,
            reclaim_activation=reclaim_activation,
        )

    @app.post("/v1/bridge/sessions/mark-dangling")
    def api_bridge_mark_dangling(req: BridgeSessionRefsRequest) -> Dict[str, Any]:
        return bridge_db.mark_dangling_by_external(req.source_client, req.external_session_ids)

    @app.post("/v1/bridge/sessions/expire-unlisted")
    def api_bridge_expire_unlisted(req: BridgeExpireUnlistedRequest) -> Dict[str, Any]:
        return bridge_db.expire_unlisted_sessions(
            req.source_client,
            ttl_days=req.ttl_days,
            prefixes=req.external_id_prefixes or None,
        )

    @app.post("/v1/bridge/sessions/reconcile")
    def api_bridge_reconcile(req: BridgeReconcileRequest) -> Dict[str, Any]:
        result = bridge_db.reconcile_dangling(
            req.source_client,
            req.known_external_ids,
            mark=req.mark_dangling,
        )
        if not req.commit:
            return {**result, "committed": False, "purged": 0}
        purge = bridge_db.purge_dangling(req.source_client, reclaim_activation=req.reclaim_activation)
        return {
            **result,
            "committed": True,
            "purged": purge["purged"],
            "mappings_removed": purge["mappings_removed"],
            "activation_reclaimed": purge["activation_reclaimed"],
        }

    @app.post("/v1/bridge/sessions/purge")
    def api_bridge_purge(req: BridgePurgeRequest) -> Dict[str, Any]:
        return bridge_db.purge_dangling(req.source_client, reclaim_activation=req.reclaim_activation)

    @app.delete("/v1/bridge/sessions/{session_uid}")
    def api_bridge_delete_session(
        session_uid: str,
        reclaim_activation: bool = Query(False),
    ) -> Dict[str, Any]:
        return bridge_db.delete_session(session_uid, reclaim_activation=reclaim_activation)

    @app.get("/v1/bridge/activations")
    def api_bridge_activations(limit: int = Query(100, ge=1, le=1000)) -> List[Dict[str, Any]]:
        return [a.model_dump() for a in bridge_db.list_activations(limit=limit)]

    @app.post("/v1/bridge/activations/reclaim")
    def api_bridge_reclaim_activations() -> Dict[str, Any]:
        reclaimed = bridge_db.reclaim_orphan_activations()
        return {"reclaimed": reclaimed, "bridge_stats": bridge_db.get_stats()}

    @app.get("/v1/bridge/collections")
    def api_bridge_collections(
        response: Response,
        limit: int = Query(20, ge=1, le=5000),
    ) -> List[Dict[str, Any]]:
        all_collections = compute_topic_collections(bridge_db, limit=None)
        response.headers["X-KOS-Total-Anchors"] = str(len(all_collections))
        return [c.model_dump() for c in all_collections[:limit]]

    @app.post("/v1/bridge/serendipity")
    def api_bridge_serendipity(req: SerendipityRequest) -> Dict[str, Any]:
        briefing = generate_serendipity_briefing(
            workspace,
            bridge_db,
            seed_node_ids=req.seed_node_ids,
            max_hops=req.max_hops,
            min_ic=req.min_ic,
            top_k=req.top_k,
            ext_packs=req.ext_packs,
            persist=req.persist,
        )
        return briefing.model_dump()

    @app.get("/v1/bridge/briefings")
    def api_bridge_briefings(limit: int = Query(10, ge=1, le=50)) -> List[Dict[str, Any]]:
        return bridge_db.list_briefings(limit=limit)

    @app.post("/v1/import/open-webui")
    def api_import_owui(req: OpenWebUIImportRequest) -> Dict[str, Any]:
        try:
            src = req.payload if req.payload is not None else req.export_path
            if src is None:
                raise ValueError("Provide either 'payload' or 'export_path'")
            res = import_open_webui_export(bridge_db, src, dry_run=req.dry_run)
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/import/cherry-studio")
    def api_import_cherry(req: CherryStudioImportRequest) -> Dict[str, Any]:
        try:
            res = import_cherry_studio_backup(
                bridge_db,
                backup_path=req.backup_path,
                dry_run=req.dry_run,
                filter_secrets=req.filter_secrets,
            )
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- Hosted WebGL 2D Knowledge World Map ----

    @app.get("/map", response_class=HTMLResponse)
    def serve_map_index() -> HTMLResponse:
        index_html = map_dir / "index.html"
        if index_html.is_file():
            return HTMLResponse(content=index_html.read_text(encoding="utf-8"))
        return HTMLResponse(content=_fallback_map_html())

    if map_dir.is_dir():
        app.mount("/map/assets", StaticFiles(directory=str(map_dir)), name="map_assets")

    return app
