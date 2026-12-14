"""Read-only L1 KOS Workspace handle, kos_meta handshake, and on-demand ATTACH manager."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

import numpy as np

from kos_engine.core.encoder import OnnxE5Encoder
from kos_engine.core.pack_labels import pack_display_name
from kos_engine.core.models import (
    ALL_FACETS,
    AeiDistribution,
    AttachedPackInfo,
    BreadcrumbNode,
    FacetCandidate,
    FacetType,
    KosMetaManifest,
    LicenseBoundaryReport,
    MapPartitionGeoJSON,
    NeighborEdge,
    ProvenanceInfo,
    RetrievalMode,
    TaxonomyAtlasResponse,
    TaxonomyChildMode,
    TaxonomyChildrenResponse,
    TaxonomySortBy,
    TaxonomySubtreeResponse,
    TraversalDirection,
    TraversalSubgraph,
    ViewportResponse,
)


class KosSchemaVersionError(RuntimeError):
    """Raised when L1 kos_meta schema_version major is incompatible with Adapter Contract v1.0."""


class KosLicenseBoundaryError(PermissionError):
    """Raised when a local_only dataset is opened without allow_local_only=True."""


def _to_readonly_sqlite_uri(path: Path) -> str:
    resolved = path.resolve()
    posix = resolved.as_posix()
    # On Windows resolved.as_posix() is 'G:/...'; SQLite URI needs 'file:/G:/...' or 'file:///G:/...'
    encoded = quote(posix, safe="/:")
    if not encoded.startswith("/"):
        encoded = "/" + encoded
    return f"file:{encoded}?mode=ro"


# One scan over a pack's nodes yields both the per-tier node counts and the per-tier
# `info_content` range. The range is what tells the viewport whether sorting a tier by
# `info_content` can change anything: when min == max every row ties, and the sorter is
# pure cost (lcsh tier 3 is 275,230 rows with a single value: ~170 ms of nothing).
#
# `GROUP BY` is unusable here -- on an attached read-only database SQLite builds an
# ephemeral index and fails with SQLITE_CANTOPEN under `query_only` -- so all twelve
# aggregates ride in one pass. Columns 0-3 are counts, then (min, max) per tier.
_TIER_STATS_SQL = (
    "SELECT "
    "SUM(min_zoom_tier = 0), SUM(min_zoom_tier = 1), "
    "SUM(min_zoom_tier = 2), SUM(min_zoom_tier = 3), "
    "MIN(CASE WHEN min_zoom_tier = 0 THEN info_content END), "
    "MAX(CASE WHEN min_zoom_tier = 0 THEN info_content END), "
    "MIN(CASE WHEN min_zoom_tier = 1 THEN info_content END), "
    "MAX(CASE WHEN min_zoom_tier = 1 THEN info_content END), "
    "MIN(CASE WHEN min_zoom_tier = 2 THEN info_content END), "
    "MAX(CASE WHEN min_zoom_tier = 2 THEN info_content END), "
    "MIN(CASE WHEN min_zoom_tier = 3 THEN info_content END), "
    "MAX(CASE WHEN min_zoom_tier = 3 THEN info_content END) "
    "FROM {schema}.kos_nodes"
)


def _flat_ic_tiers(row: Sequence) -> List[int]:
    """Tiers whose `info_content` has exactly one value, given a `_TIER_STATS_SQL` row."""
    return [
        tier
        for tier in range(4)
        if int(row[tier] or 0) > 0 and row[4 + 2 * tier] == row[5 + 2 * tier]
    ]


# A pack id is a file name, never a path: the engine keeps no list of pack names, so
# this shape check is the only thing between an HTTP caller and an arbitrary file.
_EXT_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# `core` is the L1 database itself; a file of that name inside the extension directory
# is not an extension pack and must never shadow the bound core.
_RESERVED_PACK_IDS = frozenset({"core"})


def _attached_database_limit(con: sqlite3.Connection) -> int:
    """How many extension packs one connection can hold at once (SQLite compile limit)."""
    getlimit = getattr(con, "getlimit", None)
    if getlimit is None:
        return 10
    try:
        return int(getlimit(sqlite3.SQLITE_LIMIT_ATTACHED))
    except Exception:
        return 10


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class KosWorkspace:
    """Client-agnostic read-only L1 KOS workspace implementing Adapter Contract v1.0.

    All L1 databases (core and Tier B extensions) are opened strictly read-only
    (`mode=ro` + `PRAGMA query_only = ON`). No DDL or DML writes are ever issued
    against DB II.
    """

    SUPPORTED_SCHEMA_MAJOR = 1

    def __init__(
        self,
        core_path: Path | str,
        ext_dir: Optional[Path | str] = None,
        *,
        model_dir: Optional[Path | str] = None,
        verify_sha256: bool = False,
        allow_local_only: bool = False,
    ) -> None:
        self.core_path = Path(core_path).resolve()
        if not self.core_path.is_file():
            raise FileNotFoundError(f"L1 core database not found: {self.core_path}")

        if ext_dir is not None:
            self.ext_dir = Path(ext_dir).resolve()
        else:
            sibling = self.core_path.parent / "human_kos_ext"
            self.ext_dir = sibling if sibling.is_dir() else None

        # Every directory packs can be mounted from, primary first. Distributable packs
        # live in `human_kos_ext`; packs that must never ship live beside the core in
        # `local_only_ext`. Both are mountable on the same map, and neither needs the
        # engine to know what is inside.

        self.allow_local_only = allow_local_only
        self._lock = threading.RLock()
        self._encoder = OnnxE5Encoder(Path(model_dir).resolve() if model_dir else None)

        uri = _to_readonly_sqlite_uri(self.core_path)
        self._con = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA query_only = ON;")

        self._attached: Dict[str, AttachedPackInfo] = {}
        # Cache of (pack_id, facet_type) -> (node_ids, float32_matrix)
        self._vec_cache: Dict[Tuple[str, str], Tuple[List[str], np.ndarray]] = {}
        # Core's flat-IC tiers, computed on first viewport query (84k rows, ~15 ms) so
        # opening a workspace in a test does not pay for it up front.
        self._core_flat_ic_tiers: Optional[Tuple[int, ...]] = None
        self.ext_dirs: List[Path] = []
        if self.ext_dir is not None:
            self.ext_dirs.append(self.ext_dir)
        local_only_dir = self.core_path.parent / "local_only_ext"
        if local_only_dir.is_dir() and local_only_dir not in self.ext_dirs:
            self.ext_dirs.append(local_only_dir)
        # (file name -> (mtime_ns, size, is_pack)) so /v1/meta does not reopen every
        # extension file on each render; a rebuilt pack changes both mtime and size.
        self._ext_scan_cache: Dict[str, Tuple[int, int, bool]] = {}

        self._sha256_verified: Optional[bool] = None
        if verify_sha256:
            self._sha256_verified = self._verify_manifest_sha256(self.core_path)

        self._meta = self._handshake_meta()

    @classmethod
    def open_workspace(
        cls,
        core_path: Path | str,
        ext_dir: Optional[Path | str] = None,
        *,
        model_dir: Optional[Path | str] = None,
        verify_sha256: bool = False,
        allow_local_only: bool = False,
    ) -> "KosWorkspace":
        return cls(
            core_path=core_path,
            ext_dir=ext_dir,
            model_dir=model_dir,
            verify_sha256=verify_sha256,
            allow_local_only=allow_local_only,
        )

    def close(self) -> None:
        with self._lock:
            self._vec_cache.clear()
            self._attached.clear()
            self._core_flat_ic_tiers = None
            self._con.close()

    def __enter__(self) -> "KosWorkspace":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def encoder(self) -> OnnxE5Encoder:
        return self._encoder

    @property
    def active_packages(self) -> List[str]:
        with self._lock:
            return ["core", *sorted(self._attached.keys())]

    def list_available_extensions(self) -> List[str]:
        """Every structurally valid `<pack_id>.sqlite` in the extension directory.

        Discovery is directory-driven on purpose: a pack built locally is mountable
        without an engine release, a new pack id, or an entry in any table in this
        file. A file that is not a KOS pack (no `kos_nodes` table) or that shares the
        core's reserved file name is skipped instead of surfacing a chip that cannot
        be mounted.
        """
        found: List[str] = []
        seen: set[str] = set()
        for directory in self.ext_dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.sqlite")):
                pack_id = path.stem
                if pack_id in _RESERVED_PACK_IDS or not _EXT_PACK_ID_RE.match(pack_id):
                    continue
                if pack_id in seen:
                    continue
                if self._is_pack_file(path):
                    seen.add(pack_id)
                    found.append(pack_id)
        return found

    def _is_pack_file(self, path: Path) -> bool:
        """True when `path` looks like a readable KOS pack, cached on (mtime, size)."""
        try:
            stat = path.stat()
        except OSError:
            return False
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self._ext_scan_cache.get(str(path))
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
        ok = False
        try:
            con = sqlite3.connect(_to_readonly_sqlite_uri(path), uri=True)
            try:
                names = {
                    str(row[0])
                    for row in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                # Two pack shapes exist: concept packs (`kos_nodes`) and the alias-bridge
                # pack (`cn_relations` + `cn_alias`). Anything else is not a pack.
                ok = "kos_nodes" in names or {"cn_relations", "cn_alias"} <= names
            finally:
                con.close()
        except sqlite3.Error:
            ok = False
        self._ext_scan_cache[str(path)] = (key[0], key[1], ok)
        return ok

    def _ext_pack_path(self, pack_id: str) -> Path:
        """Resolve `<ext_dir>/<pack_id>.sqlite`, rejecting anything that is not a plain id."""
        if not isinstance(pack_id, str) or not _EXT_PACK_ID_RE.match(pack_id or ""):
            raise ValueError(
                f"Invalid extension pack_id {pack_id!r}; expected [A-Za-z0-9][A-Za-z0-9_.-]*"
            )
        if pack_id in _RESERVED_PACK_IDS:
            raise ValueError(f"'{pack_id}' is the bound core database, not an extension pack")
        if not self.ext_dirs:
            raise FileNotFoundError("Extension directory ext_dir is not configured")
        for directory in self.ext_dirs:
            candidate = directory / f"{pack_id}.sqlite"
            if candidate.is_file():
                return candidate.resolve()
        return (self.ext_dirs[0] / f"{pack_id}.sqlite").resolve()

    def _verify_manifest_sha256(self, file_path: Path) -> bool:
        manifest_path = self.core_path.parent / "MANIFEST.json"
        if not manifest_path.is_file():
            return False
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        actual = _sha256_file(file_path).lower()
        target_name = file_path.name
        candidates: List[str] = []

        def _collect(obj) -> None:
            if isinstance(obj, dict):
                name = str(obj.get("filename") or obj.get("path") or obj.get("file") or "")
                sha = obj.get("sha256")
                if sha and (name == target_name or name.endswith(f"/{target_name}") or name.endswith(f"\\{target_name}")):
                    candidates.append(str(sha).lower())
                for v in obj.values():
                    _collect(v)
            elif isinstance(obj, list):
                for item in obj:
                    _collect(item)

        _collect(manifest)
        if not candidates:
            return False
        if actual not in candidates:
            raise ValueError(f"SHA-256 mismatch for {file_path.name}: actual={actual}, expected={candidates}")
        return True

    def _handshake_meta(self) -> KosMetaManifest:
        with self._lock:
            rows = self._con.execute("SELECT key, value FROM kos_meta").fetchall()
            raw = {str(r["key"]): str(r["value"]) for r in rows}
            schema_ver = raw.get("schema_version", "")
            parts = schema_ver.split(".")
            if not parts or not parts[0].isdigit() or int(parts[0]) != self.SUPPORTED_SCHEMA_MAJOR:
                raise KosSchemaVersionError(
                    f"Unsupported L1 schema_version '{schema_ver}'; expected major {self.SUPPORTED_SCHEMA_MAJOR}.x"
                )

            if not self.allow_local_only:
                local_rows = self._con.execute(
                    "SELECT source_id FROM kos_provenance WHERE dist_tier = 'local_only' LIMIT 1"
                ).fetchall()
                if local_rows:
                    raise KosLicenseBoundaryError(
                        "L1 database contains 'local_only' provenance; pass allow_local_only=True explicitly to open it."
                    )

            core_count = int(self._con.execute("SELECT COUNT(*) FROM kos_nodes").fetchone()[0])
            return KosMetaManifest(
                schema_version=schema_ver,
                embedding_model=raw.get("embedding_model", OnnxE5Encoder.MODEL_ID),
                embedding_version=raw.get("embedding_version", OnnxE5Encoder.EMBEDDING_VERSION),
                embedding_dim=int(raw.get("embedding_dim", str(OnnxE5Encoder.DIM))),
                embedding_quant=raw.get("embedding_quant", "int8"),
                layout_version=raw.get("layout_version", "umap-n15-d01-cos-s42-v1"),
                build_profile=raw.get("build_profile", "core"),
                built_at=raw.get("built_at"),
                packed_at=raw.get("packed_at"),
                core_node_count=core_count,
                mounted_node_count=core_count,
                active_packages=["core"],
                sha256_verified=self._sha256_verified,
                raw_meta=raw,
            )

    def get_meta(self) -> KosMetaManifest:
        with self._lock:
            attached = list(self._attached.values())
            mounted_standard = sum(p.node_count for p in attached if p.pack_kind == "standard")
            mounted_alias = sum(p.node_count for p in attached if p.pack_kind == "cn_rel")
            return self._meta.model_copy(
                update={
                    "active_packages": ["core", *sorted(self._attached.keys())],
                    "mounted_node_count": self._meta.core_node_count + mounted_standard,
                    "mounted_alias_count": mounted_alias,
                }
            )

    def attach_extension(self, pack_id: str) -> AttachedPackInfo:
        """Mount any structurally valid pack file; no id list decides what is mountable."""
        pack_path = self._ext_pack_path(pack_id)
        if not pack_path.is_file():
            raise FileNotFoundError(f"Extension pack not found: {pack_path}")

        with self._lock:
            if pack_id in self._attached:
                return self._attached[pack_id]
            limit = _attached_database_limit(self._con)
            if len(self._attached) >= limit:
                raise RuntimeError(
                    f"Attachment limit reached: this SQLite build allows {limit} attached "
                    f"databases and {len(self._attached)} pack(s) are mounted; detach one "
                    "before mounting another."
                )

            alias = f"ext_{pack_id}"
            uri = _to_readonly_sqlite_uri(pack_path)
            self._con.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))

            try:
                tables = {
                    str(r[0])
                    for r in self._con.execute(
                        f"SELECT name FROM {alias}.sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                prov_rows = self._con.execute(
                    f"SELECT license_spdx, dist_tier FROM {alias}.kos_provenance"
                ).fetchall()
                licenses = sorted({str(r["license_spdx"]) for r in prov_rows})
                tiers = sorted({str(r["dist_tier"]) for r in prov_rows})
                local_only = "local_only" in tiers
                if local_only and not self.allow_local_only:
                    raise KosLicenseBoundaryError(
                        f"Extension pack '{pack_id}' contains local_only sources; set allow_local_only=True explicitly."
                    )
                share_alike = ("dist_ext_sa" in tiers) or any("SA" in lic.upper() for lic in licenses)

                if "cn_relations" in tables:
                    pack_kind = "cn_rel"
                    node_count = int(self._con.execute(f"SELECT COUNT(*) FROM {alias}.cn_alias").fetchone()[0])
                    edge_count = int(self._con.execute(f"SELECT COUNT(*) FROM {alias}.cn_relations").fetchone()[0])
                    emb_count = 0
                else:
                    pack_kind = "standard"
                    node_count = int(self._con.execute(f"SELECT COUNT(*) FROM {alias}.kos_nodes").fetchone()[0])
                    edge_count = int(self._con.execute(f"SELECT COUNT(*) FROM {alias}.kos_edges").fetchone()[0])
                    emb_count = (
                        int(self._con.execute(f"SELECT COUNT(*) FROM {alias}.kos_embeddings").fetchone()[0])
                        if "kos_embeddings" in tables
                        else 0
                    )

                tier_counts: Dict[int, int] = {}
                tier_ic_flat: List[int] = []
                if pack_kind == "standard":
                    # One aggregate over a single scan: see `_TIER_STATS_SQL`.
                    row = self._con.execute(_TIER_STATS_SQL.format(schema=alias)).fetchone()
                    tier_counts = {tier: int(row[tier] or 0) for tier in range(4)}
                    tier_ic_flat = _flat_ic_tiers(row)

                info = AttachedPackInfo(
                    pack_id=pack_id,
                    db_alias=alias,
                    file_path=pack_path.name,
                    display_name=self._pack_self_label(pack_id),
                    pack_kind=pack_kind,
                    node_count=node_count,
                    embedding_count=emb_count,
                    edge_count=edge_count,
                    has_embeddings=emb_count > 0,
                    license_spdx_list=licenses,
                    dist_tiers=tiers,
                    share_alike=share_alike,
                    local_only=local_only,
                    tier_counts=tier_counts,
                    tier_ic_flat=tier_ic_flat,
                )
                self._attached[pack_id] = info
                return info
            except Exception:
                self._con.execute(f"DETACH DATABASE {alias}")
                raise

    def detach_extension(self, pack_id: str) -> None:
        with self._lock:
            info = self._attached.pop(pack_id, None)
            if info is None:
                return
            for key in [k for k in self._vec_cache if k[0] == pack_id]:
                self._vec_cache.pop(key, None)
            # Clear cached statements before DETACH so SQLite releases schema locks cleanly
            self._con.execute("PRAGMA shrink_memory;")
            self._con.execute(f"DETACH DATABASE {info.db_alias}")

    def flat_ic_tiers(self, pack_id: str = "core") -> Tuple[int, ...]:
        """LoD tiers whose `info_content` is constant, per pack (core included).

        Used by the viewport to drop the `ORDER BY info_content DESC` on tiers where every
        row ties: the ordering cannot change the selection, but the sorter still costs a
        full pass (lcsh T3: 275,230 rows, one value, ~170 ms).
        """
        if pack_id != "core":
            with self._lock:
                info = self._attached.get(pack_id)
            return tuple(info.tier_ic_flat) if info else ()
        with self._lock:
            if self._core_flat_ic_tiers is None:
                row = self._con.execute(_TIER_STATS_SQL.format(schema="main")).fetchone()
                self._core_flat_ic_tiers = tuple(_flat_ic_tiers(row))
            return self._core_flat_ic_tiers

    def _pack_self_label(self, pack_id: str) -> Optional[str]:
        """The name a pack carries in its own `kos_meta`, or None.

        A locally built pack is the only thing that knows what it is called; the engine
        must not keep a table of those names. Builders that want a readable chip write
        `pack_label_zh` / `pack_label_en` (or a single `pack_label`) into `kos_meta`.
        """
        try:
            path = self._ext_pack_path(pack_id)
        except (ValueError, FileNotFoundError):
            return None
        if not path.is_file():
            return None
        try:
            con = sqlite3.connect(_to_readonly_sqlite_uri(path), uri=True)
            try:
                rows = dict(con.execute("SELECT key, value FROM kos_meta").fetchall())
            finally:
                con.close()
        except sqlite3.Error:
            return None
        zh = str(rows.get("pack_label_zh") or "").strip()
        en = str(rows.get("pack_label_en") or "").strip()
        if zh and en:
            return f"【{zh}（{en}）】"
        return zh or en or (str(rows.get("pack_label") or "").strip() or None)

    def pack_label(self, pack_id: str) -> str:
        """One reader-facing label: published table, then the pack's own name, then id."""
        label = pack_display_name(pack_id)
        if label != pack_id:
            return label
        info = self._attached.get(pack_id)
        if info is not None and info.display_name:
            return info.display_name
        return self._pack_self_label(pack_id) or pack_id

    def get_pack_labels(self) -> Dict[str, str]:
        """Reader-facing label per mountable pack: published table first, else the pack.

        The table only covers the packs this release ships. Anything else is named by
        the pack itself, so a rebuilt or newly added local pack is readable without an
        engine change, and an unlabelled one falls back to its bare id instead of a
        plausible-looking wrong name.
        """
        with self._lock:
            ids = sorted(set(self.list_available_extensions()) | set(self._attached))
        return {pack_id: self.pack_label(pack_id) for pack_id in ids}

    def get_attached_packs(self) -> Dict[str, AttachedPackInfo]:
        with self._lock:
            return dict(self._attached)

    def _schema_prefix(self, pack_id: str) -> str:
        if pack_id == "core":
            return "main"
        info = self._attached.get(pack_id)
        if info is None:
            info = self.attach_extension(pack_id)
        return info.db_alias

    def get_node(self, node_id: str) -> Optional[Dict]:
        with self._lock:
            schemas = [("core", "main")] + [
                (pid, info.db_alias) for pid, info in self._attached.items() if info.pack_kind == "standard"
            ]
            for pid, sch in schemas:
                row = self._con.execute(
                    f"""
                    SELECT n.*, pr.source_name, pr.license_spdx, pr.dist_tier, pr.attribution_text
                    FROM {sch}.kos_nodes n
                    JOIN {sch}.kos_provenance pr ON pr.source_id = n.source_id
                    WHERE n.node_id = ?
                    """,
                    (node_id,),
                ).fetchone()
                if row is not None:
                    d = dict(row)
                    d["pack_id"] = pid
                    return d
            return None

    # ---- Delegated Adapter Contract v1.0 Domains ----

    def search_facet(
        self,
        query_text: str,
        facet: FacetType,
        *,
        mode: RetrievalMode = "hybrid",
        top_k: int = 20,
        ext_packs: Optional[Sequence[str]] = None,
        use_cn_alias_bridge: bool = False,
        zscore_normalize: bool = True,
    ) -> List[FacetCandidate]:
        from kos_engine.core.retrieval import search_facet

        return search_facet(
            self,
            query_text=query_text,
            facet=facet,
            mode=mode,
            top_k=top_k,
            ext_packs=ext_packs,
            use_cn_alias_bridge=use_cn_alias_bridge,
            zscore_normalize=zscore_normalize,
        )

    def search_all_facets(
        self,
        query_text: str,
        facets: Sequence[FacetType] = ALL_FACETS,
        *,
        mode: RetrievalMode = "hybrid",
        top_k: int = 10,
        ext_packs: Optional[Sequence[str]] = None,
        use_cn_alias_bridge: bool = False,
        zscore_normalize: bool = True,
    ) -> Dict[FacetType, List[FacetCandidate]]:
        from kos_engine.core.retrieval import search_all_facets

        return search_all_facets(
            self,
            query_text=query_text,
            facets=facets,
            mode=mode,
            top_k=top_k,
            ext_packs=ext_packs,
            use_cn_alias_bridge=use_cn_alias_bridge,
            zscore_normalize=zscore_normalize,
        )

    def get_aei_calibration(self, axis_type: str, axis_key: str) -> Optional[AeiDistribution]:
        from kos_engine.core.retrieval import get_aei_calibration

        return get_aei_calibration(self, axis_type=axis_type, axis_key=axis_key)

    def list_aei_calibration(self, axis_type: str = "onet_task", limit: int = 20) -> List[AeiDistribution]:
        from kos_engine.core.retrieval import list_aei_calibration

        return list_aei_calibration(self, axis_type=axis_type, limit=limit)

    def get_neighbors(
        self,
        node_id: str,
        *,
        relations: Optional[Sequence[str]] = None,
        direction: TraversalDirection = "both",
        polarity: int | str = 1,
        min_weight: float = 0.0,
        min_ic: float = 1.5,
        exclude_roots: bool = True,
        limit: int = 50,
    ) -> List[NeighborEdge]:
        from kos_engine.core.traversal import get_neighbors

        return get_neighbors(
            self,
            node_id=node_id,
            relations=relations,
            direction=direction,
            polarity=polarity,
            min_weight=min_weight,
            min_ic=min_ic,
            exclude_roots=exclude_roots,
            limit=limit,
        )

    def traverse_multi_hop(
        self,
        seed_node_ids: Sequence[str],
        *,
        max_hops: int = 2,
        relations: Optional[Sequence[str]] = None,
        include_negative: bool = False,
        min_ic: float = 1.5,
        exclude_roots: bool = True,
        max_nodes: int = 80,
        cross_field_only: bool = False,
        ext_packs: Optional[Sequence[str]] = None,
    ) -> TraversalSubgraph:
        from kos_engine.core.traversal import traverse_multi_hop

        return traverse_multi_hop(
            self,
            seed_node_ids=seed_node_ids,
            max_hops=max_hops,
            relations=relations,
            include_negative=include_negative,
            min_ic=min_ic,
            exclude_roots=exclude_roots,
            max_nodes=max_nodes,
            cross_field_only=cross_field_only,
            ext_packs=ext_packs,
        )

    def get_ancestry(self, node_id: str) -> List[BreadcrumbNode]:
        from kos_engine.core.traversal import get_ancestry

        return get_ancestry(self, node_id=node_id)

    def inspect_license_boundary(
        self,
        *,
        node_ids: Optional[Sequence[str]] = None,
        pack_ids: Optional[Sequence[str]] = None,
    ) -> LicenseBoundaryReport:
        from kos_engine.core.provenance import inspect_license_boundary

        return inspect_license_boundary(self, node_ids=node_ids, pack_ids=pack_ids)

    def query_viewport(
        self,
        bbox: Tuple[float, float, float, float],
        zoom_tier: int = 1,
        *,
        facets: Optional[Sequence[FacetType]] = None,
        limit: int = 2000,
        include_edges: bool = True,
    ) -> ViewportResponse:
        from kos_engine.core.spatial import query_viewport

        return query_viewport(
            self,
            bbox=bbox,
            zoom_tier=zoom_tier,
            facets=facets,
            limit=limit,
            include_edges=include_edges,
        )

    def get_map_partitions(self, facet: Optional[FacetType] = None) -> List[MapPartitionGeoJSON]:
        from kos_engine.core.spatial import get_map_partitions

        return get_map_partitions(self, facet=facet)

    def get_taxonomy_atlas(
        self,
        *,
        facet: Optional[FacetType] = None,
        ext_packs: Optional[Sequence[str]] = None,
        max_l1_per_root: int = 12,
        max_l2_per_l1: int = 6,
        include_l2: bool = True,
    ) -> TaxonomyAtlasResponse:
        from kos_engine.core.taxonomy import get_taxonomy_atlas

        return get_taxonomy_atlas(
            self,
            facet=facet,
            ext_packs=ext_packs,
            max_l1_per_root=max_l1_per_root,
            max_l2_per_l1=max_l2_per_l1,
            include_l2=include_l2,
        )

    def list_children(
        self,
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
        from kos_engine.core.taxonomy import list_children

        return list_children(
            self,
            node_id,
            mode=mode,
            sort_by=sort_by,
            label_min=label_min,
            label_max=label_max,
            facet=facet,
            offset=offset,
            limit=limit,
            ext_packs=ext_packs,
        )

    def search_subtree(
        self,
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
        from kos_engine.core.taxonomy import search_subtree

        return search_subtree(
            self,
            root_node_id,
            query_text=query_text,
            mode=mode,
            max_depth=max_depth,
            leaves_only=leaves_only,
            min_ic=min_ic,
            limit=limit,
            max_visited=max_visited,
            ext_packs=ext_packs,
        )
