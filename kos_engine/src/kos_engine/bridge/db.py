"""Independent writable DB III (`personal_bridge.sqlite`) persistence manager.

Hard architectural invariant (DEC-02 / DEC-20):
DB III is strictly separate from L1 DB II (`kos_build/release/human_kos_*.sqlite`).
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from kos_engine.bridge.models import (
    ASSISTANT_MESSAGE_ID_KEY,
    REGENERATION_INDEX_KEY,
    FacetBinding,
    NodeActivationRecord,
    SessionInput,
    SessionRecord,
)

_BRIDGE_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS bridge_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bridge_sessions (
    session_uid         TEXT PRIMARY KEY,
    source_client       TEXT NOT NULL,
    external_session_id TEXT NOT NULL,
    content_sha256      TEXT NOT NULL,
    content_text_sha256 TEXT,
    title               TEXT NOT NULL,
    title_synced_at     TEXT,
    excerpt             TEXT NOT NULL DEFAULT '',
    turn_count          INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    imported_at         TEXT NOT NULL,
    metadata_json       TEXT NOT NULL DEFAULT '{}',
    dangling_at         TEXT,
    UNIQUE (source_client, external_session_id)
);

CREATE INDEX IF NOT EXISTS idx_bridge_sessions_sha ON bridge_sessions(content_sha256);
CREATE INDEX IF NOT EXISTS idx_bridge_sessions_updated ON bridge_sessions(updated_at DESC);

CREATE TABLE IF NOT EXISTS bridge_mappings (
    mapping_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    session_uid     TEXT NOT NULL REFERENCES bridge_sessions(session_uid) ON DELETE CASCADE,
    facet_type      TEXT NOT NULL CHECK (facet_type IN ('DOMAIN', 'ACTIVITY', 'PROCESS', 'ARTIFACT', 'STANCE')),
    node_id         TEXT NOT NULL,
    pack_id         TEXT NOT NULL DEFAULT 'core',
    canonical_label TEXT NOT NULL DEFAULT '',
    breadcrumb_path TEXT NOT NULL DEFAULT '',
    confidence      REAL NOT NULL DEFAULT 1.0,
    binding_source  TEXT NOT NULL DEFAULT 'user_attach',
    attached_at     TEXT NOT NULL,
    UNIQUE (session_uid, facet_type, node_id)
);

CREATE INDEX IF NOT EXISTS idx_bridge_mappings_node ON bridge_mappings(node_id);
CREATE INDEX IF NOT EXISTS idx_bridge_mappings_facet ON bridge_mappings(facet_type, node_id);

CREATE TABLE IF NOT EXISTS bridge_node_activation (
    node_id         TEXT PRIMARY KEY,
    facet_type      TEXT NOT NULL CHECK (facet_type IN ('DOMAIN', 'ACTIVITY', 'PROCESS', 'ARTIFACT', 'STANCE')),
    pack_id         TEXT NOT NULL DEFAULT 'core',
    canonical_label TEXT NOT NULL DEFAULT '',
    touch_count     INTEGER NOT NULL DEFAULT 1,
    base_activation REAL NOT NULL DEFAULT 1.0,
    last_touched_at TEXT NOT NULL,
    half_life_days  REAL NOT NULL DEFAULT 14.0
);

CREATE TABLE IF NOT EXISTS bridge_briefings (
    briefing_id           TEXT PRIMARY KEY,
    generated_at          TEXT NOT NULL,
    seed_count            INTEGER NOT NULL DEFAULT 0,
    item_count            INTEGER NOT NULL DEFAULT 0,
    share_alike_triggered INTEGER NOT NULL DEFAULT 0,
    local_only_triggered  INTEGER NOT NULL DEFAULT 0,
    briefing_json         TEXT NOT NULL,
    briefing_markdown     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bridge_import_receipts (
    receipt_id             TEXT PRIMARY KEY,
    source_client          TEXT NOT NULL,
    input_sha256           TEXT NOT NULL,
    dry_run                INTEGER NOT NULL DEFAULT 0,
    total_seen             INTEGER NOT NULL DEFAULT 0,
    inserted_count         INTEGER NOT NULL DEFAULT 0,
    updated_count          INTEGER NOT NULL DEFAULT 0,
    skipped_count          INTEGER NOT NULL DEFAULT 0,
    private_filtered_count INTEGER NOT NULL DEFAULT 0,
    imported_at            TEXT NOT NULL
);
"""

# Open WebUI never lists an incognito chat, so a DB III row written by `/attach` inside
# one can never be condemned by the `/attach gc scan` diff (BUG-10) and would stay in the
# ledger forever. Those ids age out by TTL instead (IMPR-14): v0.13.5+ uses `temporary:`,
# earlier versions used `local:`.
UNLISTED_SESSION_ID_PREFIXES: Tuple[str, ...] = ("temporary:", "local:")

# Open WebUI renders this prefix on attached chat titles as a pure UI marker. It must
# never become part of DB III's canonical title (the adapter strips it too; the engine
# enforces the invariant for every writer).
TITLE_BADGE_PREFIX = "✦ "
DEFAULT_SESSION_TITLE = "未命名会话"


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return datetime.now(timezone.utc)


def compute_content_sha256(title: str, content_text: str) -> str:
    payload = f"{(title or '').strip()}\n---\n{(content_text or '').strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_content_text_sha256(content_text: str) -> str:
    """Content-only fingerprint, so a title rename does not change session identity."""
    return hashlib.sha256((content_text or "").strip().encode("utf-8")).hexdigest()


def normalize_session_title(source_client: str, title: str) -> str:
    """Return the canonical DB III title: strip Open WebUI's optional ``✦ `` badge."""
    raw = (title or "").strip()
    if source_client == "open_webui":
        while raw.startswith(TITLE_BADGE_PREFIX):
            raw = raw[len(TITLE_BADGE_PREFIX):].lstrip()
        if raw == TITLE_BADGE_PREFIX.strip():
            raw = ""
    return raw


def compute_effective_activation(
    base_activation: float,
    last_touched_at: str,
    half_life_days: float = 14.0,
    now: Optional[datetime] = None,
) -> float:
    ref = now or datetime.now(timezone.utc)
    dt = _parse_iso(last_touched_at)
    age_days = max(0.0, (ref - dt).total_seconds() / 86400.0)
    hl = max(0.5, float(half_life_days))
    return round(float(base_activation) * math.pow(0.5, age_days / hl), 6)


class PersonalBridgeDB:
    """Writable personal mapping ledger (DB III: `personal_bridge.sqlite`)."""

    SCHEMA_VERSION = "1.2.0"

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).resolve()
        # Hard guard: never write DB III into L1 release artifacts
        lower_parts = [p.lower() for p in self.db_path.parts]
        if "human_kos_core.sqlite" in lower_parts or "human_kos_ext" in lower_parts:
            raise ValueError(f"Refusing to place DB III inside L1 database path: {self.db_path}")
        if self.db_path.name.lower().startswith("human_kos_"):
            raise ValueError(f"DB III filename must not collide with L1 DB II naming: {self.db_path.name}")

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._con.executescript(_BRIDGE_DDL)
            # Additive migration for DB III files created before the dangling
            # review workflow existed (schema 1.0.0 -> 1.1.0). `CREATE TABLE IF
            # NOT EXISTS` is a no-op on an existing file, so the column and its
            # index are added here instead of inside the DDL script.
            columns = {str(row["name"]) for row in self._con.execute("PRAGMA table_info(bridge_sessions)").fetchall()}
            if "dangling_at" not in columns:
                self._con.execute("ALTER TABLE bridge_sessions ADD COLUMN dangling_at TEXT")
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_bridge_sessions_dangling ON bridge_sessions(dangling_at)"
            )
            # Schema 1.1.0 -> 1.2.0: title-only sync needs a title timestamp and a
            # content-only fingerprint (the legacy content_sha256 includes the title).
            if "content_text_sha256" not in columns:
                self._con.execute("ALTER TABLE bridge_sessions ADD COLUMN content_text_sha256 TEXT")
            if "title_synced_at" not in columns:
                self._con.execute("ALTER TABLE bridge_sessions ADD COLUMN title_synced_at TEXT")
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_bridge_sessions_content_text_sha "
                "ON bridge_sessions(content_text_sha256)"
            )
            # One-time cleanup for Open WebUI rows polluted before the badge was stripped
            # on the way in. The adapter also strips it; this catches historical rows on
            # the next engine start without changing content fingerprints or updated_at.
            legacy_badge_ts = _utcnow_iso()
            for title_row in self._con.execute(
                "SELECT session_uid, title FROM bridge_sessions "
                "WHERE source_client = 'open_webui' AND title LIKE '✦ %'"
            ).fetchall():
                cleaned_title = normalize_session_title("open_webui", str(title_row["title"]))
                if not cleaned_title or cleaned_title == title_row["title"]:
                    continue
                self._con.execute(
                    "UPDATE bridge_sessions SET title = ?, title_synced_at = ? WHERE session_uid = ?",
                    (cleaned_title, legacy_badge_ts, str(title_row["session_uid"])),
                )
            # Every DB III session carries the regeneration ordinal key; older rows get the
            # explicit null ("not applicable") default without touching updated_at.
            for row in self._con.execute(
                "SELECT session_uid, metadata_json FROM bridge_sessions"
            ).fetchall():
                raw = row["metadata_json"] or "{}"
                try:
                    meta = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(meta, dict):
                    continue
                changed = False
                if REGENERATION_INDEX_KEY not in meta:
                    meta[REGENERATION_INDEX_KEY] = None
                    changed = True
                if ASSISTANT_MESSAGE_ID_KEY not in meta:
                    meta[ASSISTANT_MESSAGE_ID_KEY] = None
                    changed = True
                if not changed:
                    continue
                self._con.execute(
                    "UPDATE bridge_sessions SET metadata_json = ? WHERE session_uid = ?",
                    (json.dumps(meta, ensure_ascii=False), str(row["session_uid"])),
                )
            now = _utcnow_iso()
            self._con.execute(
                """
                INSERT INTO bridge_meta (key, value, updated_at)
                VALUES ('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (self.SCHEMA_VERSION, now),
            )
            self._con.commit()

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def __enter__(self) -> "PersonalBridgeDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def upsert_session(self, session: SessionInput) -> Tuple[SessionRecord, bool, str]:
        """Insert or update a session using dual-key idempotency (`source_client`+`external_id` & `content_sha256`).

        Returns `(record, reconnected_by_fingerprint, action)` where action is 'inserted' | 'updated' | 'unchanged'.
        """
        now = _utcnow_iso()
        title = normalize_session_title(session.source_client, session.title) or DEFAULT_SESSION_TITLE
        content_text_sha = compute_content_text_sha256(session.content_text)
        content_sha = compute_content_sha256(title, session.content_text)
        excerpt = (session.excerpt or session.content_text or title).strip()[:280]
        created_at = session.created_at or now
        updated_at = session.updated_at or now
        session_meta = dict(session.metadata or {})
        generation_provided = REGENERATION_INDEX_KEY in session_meta
        anchor_provided = ASSISTANT_MESSAGE_ID_KEY in session_meta
        # Every DB III session carries the keys; null is the "not applicable" default for
        # clients that have no sibling/regeneration concept or message identity.
        session_meta.setdefault(REGENERATION_INDEX_KEY, None)
        session_meta.setdefault(ASSISTANT_MESSAGE_ID_KEY, None)
        meta_json = json.dumps(session_meta, ensure_ascii=False)

        with self._lock:
            existing = self._con.execute(
                """
                SELECT * FROM bridge_sessions
                WHERE source_client = ? AND external_session_id = ?
                """,
                (session.source_client, session.external_session_id),
            ).fetchone()

            if existing is not None:
                existing_meta = {}
                try:
                    existing_meta = json.loads(existing["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    existing_meta = {}
                generation_changed = generation_provided and (
                    existing_meta.get(REGENERATION_INDEX_KEY)
                    != session_meta.get(REGENERATION_INDEX_KEY)
                )
                anchor_changed = anchor_provided and (
                    existing_meta.get(ASSISTANT_MESSAGE_ID_KEY)
                    != session_meta.get(ASSISTANT_MESSAGE_ID_KEY)
                )
                existing_content_text_sha = (
                    existing["content_text_sha256"]
                    if "content_text_sha256" in existing.keys()
                    else None
                )
                if (
                    existing["content_sha256"] == content_sha
                    and existing_content_text_sha == content_text_sha
                    and existing["title"] == title
                    and int(existing["turn_count"]) == int(session.turn_count)
                    and not generation_changed
                    and not anchor_changed
                ):
                    return self.get_session(str(existing["session_uid"])), False, "unchanged"
                title_changed = existing["title"] != title
                title_synced_at = (
                    now
                    if title_changed
                    else (
                        existing["title_synced_at"]
                        if "title_synced_at" in existing.keys()
                        else None
                    )
                )
                self._con.execute(
                    """
                    UPDATE bridge_sessions
                    SET content_sha256 = ?, content_text_sha256 = ?, title = ?, title_synced_at = ?,
                        excerpt = ?, turn_count = ?,
                        updated_at = ?, metadata_json = ?
                    WHERE session_uid = ?
                    """,
                    (
                        content_sha,
                        content_text_sha,
                        title,
                        title_synced_at,
                        excerpt,
                        int(session.turn_count),
                        updated_at,
                        meta_json,
                        existing["session_uid"],
                    ),
                )
                self._con.commit()
                return self.get_session(str(existing["session_uid"])), False, "updated"

            # R4 cross-client migration reconnection. Since schema 1.2.0 the identity
            # fingerprint is content-only, so a rename on one client still reconnects.
            # Legacy rows have NULL there for now; fall back to the old title+content hash.
            fp_match = None
            empty_content_sha = compute_content_text_sha256("")
            if content_text_sha != empty_content_sha:
                fp_match = self._con.execute(
                    "SELECT * FROM bridge_sessions WHERE content_text_sha256 = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (content_text_sha,),
                ).fetchone()
            if fp_match is None:
                fp_match = self._con.execute(
                    "SELECT * FROM bridge_sessions "
                    "WHERE content_text_sha256 IS NULL AND content_sha256 = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (content_sha,),
                ).fetchone()
            reconnected = False
            if fp_match is not None:
                reconnected = True
                session_uid = str(fp_match["session_uid"])
                # Merge alias info into metadata rather than duplicating mappings
                old_meta = json.loads(fp_match["metadata_json"] or "{}")
                old_meta.setdefault(REGENERATION_INDEX_KEY, None)
                old_meta.setdefault(ASSISTANT_MESSAGE_ID_KEY, None)
                aliases = list(old_meta.get("client_aliases", []))
                alias_entry = {
                    "source_client": session.source_client,
                    "external_session_id": session.external_session_id,
                }
                if alias_entry not in aliases:
                    aliases.append(alias_entry)
                old_meta["client_aliases"] = aliases
                self._con.execute(
                    """
                    UPDATE bridge_sessions
                    SET updated_at = ?, metadata_json = ?
                    WHERE session_uid = ?
                    """,
                    (updated_at, json.dumps(old_meta, ensure_ascii=False), session_uid),
                )
                self._con.commit()
                return self.get_session(session_uid), reconnected, "updated"

            session_uid = f"sess_{uuid.uuid4().hex[:16]}"
            self._con.execute(
                """
                INSERT INTO bridge_sessions (
                    session_uid, source_client, external_session_id, content_sha256,
                    content_text_sha256, title, title_synced_at, excerpt, turn_count,
                    created_at, updated_at, imported_at, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_uid,
                    session.source_client,
                    session.external_session_id,
                    content_sha,
                    content_text_sha,
                    title,
                    now,
                    excerpt,
                    int(session.turn_count),
                    created_at,
                    updated_at,
                    now,
                    meta_json,
                ),
            )
            self._con.commit()
            return self.get_session(session_uid), False, "inserted"

    def get_session(self, session_uid: str) -> Optional[SessionRecord]:
        with self._lock:
            row = self._con.execute(
                "SELECT * FROM bridge_sessions WHERE session_uid = ?",
                (session_uid,),
            ).fetchone()
            if row is None:
                return None
            mrows = self._con.execute(
                """
                SELECT facet_type, node_id, pack_id, canonical_label, breadcrumb_path,
                       confidence, binding_source, attached_at
                FROM bridge_mappings
                WHERE session_uid = ?
                ORDER BY facet_type, attached_at DESC
                """,
                (session_uid,),
            ).fetchall()
            mappings = [FacetBinding(**dict(m)) for m in mrows]
            dangling_raw = row["dangling_at"] if "dangling_at" in row.keys() else None
            content_text_raw = (
                row["content_text_sha256"] if "content_text_sha256" in row.keys() else None
            )
            title_synced_raw = row["title_synced_at"] if "title_synced_at" in row.keys() else None
            return SessionRecord(
                session_uid=str(row["session_uid"]),
                source_client=str(row["source_client"]),
                external_session_id=str(row["external_session_id"]),
                content_sha256=str(row["content_sha256"]),
                content_text_sha256=str(content_text_raw) if content_text_raw else None,
                title=str(row["title"]),
                title_synced_at=str(title_synced_raw) if title_synced_raw else None,
                excerpt=str(row["excerpt"]),
                turn_count=int(row["turn_count"]),
                created_at=str(row["created_at"]),
                updated_at=str(row["updated_at"]),
                imported_at=str(row["imported_at"]),
                metadata=json.loads(row["metadata_json"] or "{}"),
                mappings=mappings,
                dangling_at=str(dangling_raw) if dangling_raw else None,
            )

    def list_sessions(self, limit: int = 50, source_client: Optional[str] = None) -> List[SessionRecord]:
        limit = max(1, min(int(limit), 500))
        with self._lock:
            if source_client:
                rows = self._con.execute(
                    """
                    SELECT session_uid FROM bridge_sessions
                    WHERE source_client = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (source_client, limit),
                ).fetchall()
            else:
                rows = self._con.execute(
                    "SELECT session_uid FROM bridge_sessions ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [s for r in rows if (s := self.get_session(str(r["session_uid"]))) is not None]


    def list_session_title_index(self, source_client: str) -> List[Dict[str, Any]]:
        """Return every id this client can use to address a DB III session, in one scan.

        The periodic reconciler needs `(external_id, title)` only, without loading
        mappings (which would turn the list into an N+1 query). R4-reconnected sessions
        keep their creator identity, so their client aliases are included as well.
        """
        with self._lock:
            rows = self._con.execute(
                """
                SELECT session_uid, source_client, external_session_id, title,
                       title_synced_at, metadata_json
                FROM bridge_sessions
                ORDER BY updated_at DESC
                """
            ).fetchall()
        entries: List[Dict[str, Any]] = []
        seen: set = set()
        for row in rows:
            session_uid = str(row["session_uid"])
            if str(row["source_client"]) == source_client:
                key = (session_uid, str(row["external_session_id"]))
                if key not in seen:
                    seen.add(key)
                    entries.append(
                        {
                            "session_uid": session_uid,
                            "source_client": source_client,
                            "external_session_id": str(row["external_session_id"]),
                            "title": str(row["title"]),
                            "title_synced_at": (
                                str(row["title_synced_at"]) if row["title_synced_at"] else None
                            ),
                            "is_alias": False,
                        }
                    )
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            for alias in meta.get("client_aliases") or []:
                if not isinstance(alias, dict):
                    continue
                if alias.get("source_client") != source_client:
                    continue
                alias_external_id = str(alias.get("external_session_id") or "")
                if not alias_external_id:
                    continue
                key = (session_uid, alias_external_id)
                if key in seen:
                    continue
                seen.add(key)
                entries.append(
                    {
                        "session_uid": session_uid,
                        "source_client": source_client,
                        "external_session_id": alias_external_id,
                        "title": str(row["title"]),
                        "title_synced_at": (
                            str(row["title_synced_at"]) if row["title_synced_at"] else None
                        ),
                        "is_alias": True,
                    }
                )
        return entries

    @staticmethod
    def _metadata_matches_client(metadata_json: str, source_client: str) -> bool:
        try:
            meta = json.loads(metadata_json or "{}")
        except (TypeError, ValueError):
            return False
        return any(
            isinstance(alias, dict) and alias.get("source_client") == source_client
            for alias in meta.get("client_aliases") or []
        )

    def sync_session_titles(self, source_client: str, items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Apply title-only updates by `session_uid` or client id; never creates rows.

        Only `title` and `title_synced_at` change. `updated_at` stays untouched so a
        rename does not reorder the map ledger, and the fingerprints are recomputed only
        when a full session upsert arrives (title-only callers have no content text).
        """
        now = _utcnow_iso()
        updated_uids: List[str] = []
        unchanged_uids: List[str] = []
        skipped_empty: List[str] = []
        missing_refs: List[str] = []
        with self._lock:
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                session_uid = str(raw_item.get("session_uid") or "").strip()
                external_id = str(raw_item.get("external_session_id") or "").strip()
                ref = session_uid or external_id
                row = None
                if session_uid:
                    candidate = self._con.execute(
                        """
                        SELECT session_uid, source_client, external_session_id, title, metadata_json
                        FROM bridge_sessions WHERE session_uid = ?
                        """,
                        (session_uid,),
                    ).fetchone()
                    if candidate is not None and (
                        str(candidate["source_client"]) == source_client
                        or self._metadata_matches_client(str(candidate["metadata_json"] or ""), source_client)
                    ):
                        row = candidate
                    else:
                        session_uid = ""
                if row is None and external_id:
                    resolved_uid = self._find_session_uid(source_client, external_id)
                    if resolved_uid:
                        row = self._con.execute(
                            """
                            SELECT session_uid, source_client, external_session_id, title, metadata_json
                            FROM bridge_sessions WHERE session_uid = ?
                            """,
                            (resolved_uid,),
                        ).fetchone()
                if row is None:
                    missing_refs.append(ref)
                    continue
                resolved_uid = str(row["session_uid"])
                normalized = normalize_session_title(source_client, str(raw_item.get("title") or ""))
                if not normalized:
                    skipped_empty.append(resolved_uid)
                    continue
                if str(row["title"]) == normalized:
                    unchanged_uids.append(resolved_uid)
                    continue
                self._con.execute(
                    "UPDATE bridge_sessions SET title = ?, title_synced_at = ? WHERE session_uid = ?",
                    (normalized, now, resolved_uid),
                )
                updated_uids.append(resolved_uid)
            self._con.commit()
        return {
            "source_client": source_client,
            "requested": len(items),
            "updated": len(updated_uids),
            "unchanged": len(unchanged_uids),
            "missing": len(missing_refs),
            "skipped_empty": len(skipped_empty),
            "updated_session_uids": updated_uids,
            "missing_refs": missing_refs,
            "title_synced_at": now if updated_uids else None,
        }

    # ---- Session lifecycle: delete, dangling review, reconcile ----

    def _find_session_uid(self, source_client: str, external_session_id: str) -> Optional[str]:
        """Resolve one session by its client identity, including R4 alias reconnections.

        A fingerprint-reconnected session keeps the identity of the client that
        created it; the newer client id only lives in `metadata.client_aliases`.
        Deleting by the alias (which is what an event hook receives) therefore
        needs a second, metadata-aware pass.
        """
        with self._lock:
            row = self._con.execute(
                """
                SELECT session_uid FROM bridge_sessions
                WHERE source_client = ? AND external_session_id = ?
                """,
                (source_client, external_session_id),
            ).fetchone()
            if row is not None:
                return str(row["session_uid"])
            for alias_row in self._con.execute("SELECT session_uid, metadata_json FROM bridge_sessions").fetchall():
                try:
                    meta = json.loads(alias_row["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                for alias in meta.get("client_aliases") or []:
                    if not isinstance(alias, dict):
                        continue
                    if (
                        alias.get("source_client") == source_client
                        and alias.get("external_session_id") == external_session_id
                    ):
                        return str(alias_row["session_uid"])
        return None

    def get_session_by_external(
        self, source_client: str, external_session_id: str
    ) -> Optional[SessionRecord]:
        """Resolve a session by client identity, including R4 alias reconnections."""
        session_uid = self._find_session_uid(source_client, external_session_id)
        if session_uid is None:
            return None
        return self.get_session(session_uid)

    def delete_session(self, session_uid: str, *, reclaim_activation: bool = False) -> Dict[str, Any]:
        """Delete one DB III session plus its facet mappings (idempotent).

        `bridge_mappings` also carries `ON DELETE CASCADE`, but the rows are
        removed explicitly here so the caller gets an exact removal count.
        Activation is only reclaimed for nodes that no remaining mapping still
        references, so a concept touched by other sessions keeps its ledger row.
        """
        with self._lock:
            row = self._con.execute(
                "SELECT session_uid, source_client, external_session_id FROM bridge_sessions WHERE session_uid = ?",
                (session_uid,),
            ).fetchone()
            if row is None:
                return {
                    "deleted": False,
                    "session_uid": session_uid,
                    "source_client": None,
                    "external_session_id": None,
                    "mappings_removed": 0,
                    "activation_reclaimed": 0,
                }

            node_ids = [
                str(r["node_id"])
                for r in self._con.execute(
                    "SELECT DISTINCT node_id FROM bridge_mappings WHERE session_uid = ?",
                    (session_uid,),
                ).fetchall()
            ]
            cursor_mappings = self._con.execute(
                "DELETE FROM bridge_mappings WHERE session_uid = ?", (session_uid,)
            )
            mappings_removed = max(int(cursor_mappings.rowcount or 0), 0)
            cursor_session = self._con.execute(
                "DELETE FROM bridge_sessions WHERE session_uid = ?", (session_uid,)
            )
            deleted = bool(cursor_session.rowcount and cursor_session.rowcount > 0)

            activation_reclaimed = 0
            if reclaim_activation:
                for node_id in node_ids:
                    still_used = self._con.execute(
                        "SELECT 1 FROM bridge_mappings WHERE node_id = ? LIMIT 1", (node_id,)
                    ).fetchone()
                    if still_used is not None:
                        continue
                    cursor_activation = self._con.execute(
                        "DELETE FROM bridge_node_activation WHERE node_id = ?", (node_id,)
                    )
                    activation_reclaimed += max(int(cursor_activation.rowcount or 0), 0)

            self._con.commit()
            return {
                "deleted": deleted,
                "session_uid": str(row["session_uid"]),
                "source_client": str(row["source_client"]),
                "external_session_id": str(row["external_session_id"]),
                "mappings_removed": mappings_removed,
                "activation_reclaimed": activation_reclaimed,
            }

    def delete_session_by_external(
        self,
        source_client: str,
        external_session_id: str,
        *,
        reclaim_activation: bool = False,
    ) -> Dict[str, Any]:
        """Delete the session owned by `(source_client, external_session_id)`; idempotent on miss."""
        session_uid = self._find_session_uid(source_client, external_session_id)
        if session_uid is None:
            return {
                "deleted": False,
                "session_uid": None,
                "source_client": source_client,
                "external_session_id": external_session_id,
                "mappings_removed": 0,
                "activation_reclaimed": 0,
            }
        return self.delete_session(session_uid, reclaim_activation=reclaim_activation)

    def mark_dangling_by_external(self, source_client: str, external_session_ids: List[str]) -> Dict[str, Any]:
        """Mark sessions whose source conversation the client reports as deleted.

        Marking never frees the ledger: the mappings stay reviewable until a
        human (or an explicit purge call) decides.
        """
        now = _utcnow_iso()
        marked: List[str] = []
        already: List[str] = []
        unknown: List[str] = []
        with self._lock:
            for external_session_id in external_session_ids:
                session_uid = self._find_session_uid(source_client, external_session_id)
                if session_uid is None:
                    unknown.append(external_session_id)
                    continue
                row = self._con.execute(
                    "SELECT dangling_at FROM bridge_sessions WHERE session_uid = ?", (session_uid,)
                ).fetchone()
                if row is not None and row["dangling_at"]:
                    already.append(session_uid)
                    continue
                self._con.execute(
                    "UPDATE bridge_sessions SET dangling_at = ? WHERE session_uid = ?", (now, session_uid)
                )
                marked.append(session_uid)
            self._con.commit()
        return {
            "source_client": source_client,
            "marked": len(marked),
            "already_dangling": len(already),
            "unknown": len(unknown),
            "session_uids": marked,
            "unknown_external_session_ids": unknown,
        }

    def clear_dangling(self, session_uid: str) -> bool:
        """Un-mark a session (the conversation is reachable again)."""
        with self._lock:
            cursor = self._con.execute(
                "UPDATE bridge_sessions SET dangling_at = NULL WHERE session_uid = ? AND dangling_at IS NOT NULL",
                (session_uid,),
            )
            self._con.commit()
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def list_dangling_sessions(
        self, source_client: Optional[str] = None, limit: int = 200
    ) -> List[SessionRecord]:
        limit = max(1, min(int(limit), 500))
        with self._lock:
            if source_client:
                rows = self._con.execute(
                    """
                    SELECT session_uid FROM bridge_sessions
                    WHERE dangling_at IS NOT NULL AND source_client = ?
                    ORDER BY dangling_at DESC
                    LIMIT ?
                    """,
                    (source_client, limit),
                ).fetchall()
            else:
                rows = self._con.execute(
                    """
                    SELECT session_uid FROM bridge_sessions
                    WHERE dangling_at IS NOT NULL
                    ORDER BY dangling_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [s for r in rows if (s := self.get_session(str(r["session_uid"]))) is not None]

    def reconcile_dangling(
        self,
        source_client: str,
        known_external_ids: List[str],
        *,
        mark: bool = True,
    ) -> Dict[str, Any]:
        """Diff DB III against the client's current conversation ids.

        Used to repair records that predate the `chat.deleted` event hook, and to
        self-heal after an event was dropped while kos-engine was down. Only the
        named client's sessions are considered; other clients keep their ledger.
        """
        known = {str(item) for item in known_external_ids}
        orphan_uids: List[str] = []
        newly_marked = 0
        with self._lock:
            rows = self._con.execute(
                "SELECT session_uid, external_session_id, dangling_at FROM bridge_sessions WHERE source_client = ?",
                (source_client,),
            ).fetchall()
            for row in rows:
                if str(row["external_session_id"]) in known:
                    continue
                orphan_uids.append(str(row["session_uid"]))
                if mark and not row["dangling_at"]:
                    self._con.execute(
                        "UPDATE bridge_sessions SET dangling_at = ? WHERE session_uid = ?",
                        (_utcnow_iso(), str(row["session_uid"])),
                    )
                    newly_marked += 1
            self._con.commit()
        return {
            "source_client": source_client,
            "scanned": len(rows),
            "known": len(known),
            "orphans": orphan_uids,
            "newly_marked": newly_marked,
        }

    def expire_unlisted_sessions(
        self,
        source_client: str,
        *,
        ttl_days: float,
        prefixes: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Age out the sessions the scan has to spare, and never delete on the way.

        An incognito chat is alive but unlistable, so the `/attach gc scan` diff keeps
        its rows on the live side forever (BUG-10) and nothing would ever reclaim them.
        This pass gives those rows a TTL: once expired they are *marked* — never
        deleted — so the ordinary `/attach gc` review and its `confirm` step own the
        actual removal, exactly as on the `chat.deleted` path.

        A mark is withdrawn when the row was touched after it was set: an `/attach` in
        that chat is proof the conversation is reachable again, which is the same
        meaning `clear_dangling()` has everywhere else. Without that rule a mark could
        never be rejected, because this pass is the only thing that writes it.

        Only `source_client`'s rows are considered, only unlistable prefixes are
        matched, and already-marked rows are not re-stamped. `ttl_days <= 0` disables
        the pass and reports `enabled: false`.
        """
        ttl = float(ttl_days)
        prefix_list = tuple(prefix for prefix in (prefixes or UNLISTED_SESSION_ID_PREFIXES) if prefix)
        summary: Dict[str, Any] = {
            "source_client": source_client,
            "ttl_days": ttl,
            "prefixes": list(prefix_list),
            "enabled": ttl > 0 and bool(prefix_list),
            "unlisted": 0,
            "expired": [],
            "marked": 0,
            "renewed": [],
            "cleared": 0,
            "sessions": [],
        }
        if not summary["enabled"]:
            return summary

        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=ttl)
        clause = " OR ".join("substr(external_session_id, 1, ?) = ?" for _ in prefix_list)
        params: List[Any] = [source_client]
        for prefix in prefix_list:
            params.extend([len(prefix), prefix])

        with self._lock:
            rows = self._con.execute(
                f"""
                SELECT session_uid, external_session_id, updated_at, dangling_at
                FROM bridge_sessions
                WHERE source_client = ? AND ({clause})
                ORDER BY updated_at ASC
                """,
                tuple(params),
            ).fetchall()
            live = [row for row in rows if not row["dangling_at"]]
            expired = [row for row in live if _parse_iso(str(row["updated_at"])) < cutoff]
            renewed = [
                row
                for row in rows
                if row["dangling_at"]
                # Timestamps are second-precision, so an `/attach` in the same second as
                # the mark still counts as having happened after it.
                and _parse_iso(str(row["updated_at"])) >= _parse_iso(str(row["dangling_at"]))
            ]
            stamp = _utcnow_iso()
            for row in expired:
                self._con.execute(
                    "UPDATE bridge_sessions SET dangling_at = ? WHERE session_uid = ? AND dangling_at IS NULL",
                    (stamp, str(row["session_uid"])),
                )
            for row in renewed:
                self._con.execute(
                    "UPDATE bridge_sessions SET dangling_at = NULL WHERE session_uid = ?",
                    (str(row["session_uid"]),),
                )
            self._con.commit()

        summary.update(
            unlisted=len(live),
            expired=[str(row["session_uid"]) for row in expired],
            marked=len(expired),
            renewed=[str(row["session_uid"]) for row in renewed],
            cleared=len(renewed),
            sessions=[
                {
                    "session_uid": str(row["session_uid"]),
                    "external_session_id": str(row["external_session_id"]),
                    "updated_at": str(row["updated_at"]),
                }
                for row in expired
            ],
        )
        return summary

    def purge_dangling(
        self, source_client: Optional[str] = None, *, reclaim_activation: bool = False
    ) -> Dict[str, Any]:
        """Delete every dangling session (optionally scoped to one client)."""
        dangling = self.list_dangling_sessions(source_client=source_client, limit=500)
        removed: List[Dict[str, Any]] = []
        for session in dangling:
            removed.append(self.delete_session(session.session_uid, reclaim_activation=reclaim_activation))
        return {
            "purged": sum(1 for item in removed if item.get("deleted")),
            "mappings_removed": sum(int(item.get("mappings_removed") or 0) for item in removed),
            "activation_reclaimed": sum(int(item.get("activation_reclaimed") or 0) for item in removed),
            "sessions": removed,
        }

    def reclaim_orphan_activations(self) -> int:
        """Drop activation rows no mapping references any more.

        Single-session deletes keep activation by default (a concept touched by
        other sessions must survive). This pass cleans up whatever those deletes
        left behind, without touching a node that still has a mapping.
        """
        with self._lock:
            cursor = self._con.execute(
                """
                DELETE FROM bridge_node_activation
                WHERE node_id NOT IN (SELECT DISTINCT node_id FROM bridge_mappings)
                """
            )
            self._con.commit()
            return max(int(cursor.rowcount or 0), 0)

    def add_mappings(
        self,
        session_uid: str,
        bindings: List[FacetBinding],
        *,
        half_life_days: float = 14.0,
        replace_existing: bool = False,
    ) -> List[FacetBinding]:
        """Persist bindings; replace_existing makes this the session's complete new anchor set.

        Auto-attach is a full re-mount: every previous mapping of the session (including
        manually confirmed ones) is replaced by the verified bindings of this run. Manual
        /attach confirm calls keep the additive default.
        """
        now = _utcnow_iso()
        applied: List[FacetBinding] = []
        with self._lock:
            try:
                if replace_existing:
                    self._con.execute(
                        "DELETE FROM bridge_mappings WHERE session_uid = ?",
                        (session_uid,),
                    )
                for b in bindings:
                    self._con.execute(
                        """
                        INSERT INTO bridge_mappings (
                            session_uid, facet_type, node_id, pack_id,
                            canonical_label, breadcrumb_path, confidence, binding_source, attached_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_uid, facet_type, node_id) DO UPDATE SET
                            confidence = excluded.confidence,
                            canonical_label = excluded.canonical_label,
                            breadcrumb_path = excluded.breadcrumb_path,
                            attached_at = excluded.attached_at
                        """,
                        (
                            session_uid,
                            b.facet_type,
                            b.node_id,
                            b.pack_id,
                            b.canonical_label,
                            b.breadcrumb_path,
                            float(b.confidence),
                            b.binding_source,
                            now,
                        ),
                    )
                    # Update node activation ledger with decay-aware accumulation
                    act = self._con.execute(
                        "SELECT touch_count, base_activation, last_touched_at, half_life_days FROM bridge_node_activation WHERE node_id = ?",
                        (b.node_id,),
                    ).fetchone()
                    if act is None:
                        self._con.execute(
                            """
                            INSERT INTO bridge_node_activation (
                                node_id, facet_type, pack_id, canonical_label,
                                touch_count, base_activation, last_touched_at, half_life_days
                            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                            """,
                            (b.node_id, b.facet_type, b.pack_id, b.canonical_label, float(b.confidence), now, half_life_days),
                        )
                    else:
                        decayed = compute_effective_activation(
                            float(act["base_activation"]),
                            str(act["last_touched_at"]),
                            float(act["half_life_days"]),
                        )
                        new_base = round(decayed + float(b.confidence), 6)
                        self._con.execute(
                            """
                            UPDATE bridge_node_activation
                            SET touch_count = touch_count + 1,
                                base_activation = ?,
                                last_touched_at = ?,
                                canonical_label = ?
                            WHERE node_id = ?
                            """,
                            (new_base, now, b.canonical_label, b.node_id),
                        )
                    applied.append(b.model_copy(update={"attached_at": now}))
                self._con.commit()
            except Exception:
                self._con.rollback()
                raise
        if replace_existing:
            # Nodes that only the discarded automatic selection referenced must not stay
            # active. Shared nodes keep their accumulated activation, matching session delete.
            self.reclaim_orphan_activations()
        return applied

    def list_activations(self, limit: int = 100, now: Optional[datetime] = None) -> List[NodeActivationRecord]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._con.execute(
                """
                SELECT node_id, facet_type, pack_id, canonical_label,
                       touch_count, base_activation, last_touched_at, half_life_days
                FROM bridge_node_activation
                """
            ).fetchall()
        out = [
            NodeActivationRecord(
                node_id=str(r["node_id"]),
                facet_type=r["facet_type"],
                pack_id=str(r["pack_id"]),
                canonical_label=str(r["canonical_label"]),
                touch_count=int(r["touch_count"]),
                base_activation=float(r["base_activation"]),
                effective_activation=compute_effective_activation(
                    float(r["base_activation"]),
                    str(r["last_touched_at"]),
                    float(r["half_life_days"]),
                    now=now,
                ),
                last_touched_at=str(r["last_touched_at"]),
                half_life_days=float(r["half_life_days"]),
            )
            for r in rows
        ]
        out.sort(key=lambda r: (r.effective_activation, r.touch_count), reverse=True)
        return out[:limit]

    def save_briefing(self, briefing_id: str, generated_at: str, seed_count: int, item_count: int, share_alike: bool, local_only: bool, briefing_json: str, briefing_markdown: str) -> None:
        with self._lock:
            self._con.execute(
                """
                INSERT OR REPLACE INTO bridge_briefings (
                    briefing_id, generated_at, seed_count, item_count,
                    share_alike_triggered, local_only_triggered, briefing_json, briefing_markdown
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    briefing_id,
                    generated_at,
                    int(seed_count),
                    int(item_count),
                    1 if share_alike else 0,
                    1 if local_only else 0,
                    briefing_json,
                    briefing_markdown,
                ),
            )
            self._con.commit()

    def list_briefings(self, limit: int = 20) -> List[Dict]:
        limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._con.execute(
                """
                SELECT briefing_id, generated_at, seed_count, item_count,
                       share_alike_triggered, local_only_triggered, briefing_json, briefing_markdown
                FROM bridge_briefings
                ORDER BY generated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [json.loads(r["briefing_json"]) for r in rows]

    def record_import_receipt(
        self,
        source_client: str,
        input_sha256: str,
        dry_run: bool,
        total_seen: int,
        inserted_count: int,
        updated_count: int,
        skipped_count: int,
        private_filtered_count: int = 0,
    ) -> str:
        receipt_id = f"imp_{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._con.execute(
                """
                INSERT INTO bridge_import_receipts (
                    receipt_id, source_client, input_sha256, dry_run,
                    total_seen, inserted_count, updated_count, skipped_count,
                    private_filtered_count, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    source_client,
                    input_sha256,
                    1 if dry_run else 0,
                    int(total_seen),
                    int(inserted_count),
                    int(updated_count),
                    int(skipped_count),
                    int(private_filtered_count),
                    _utcnow_iso(),
                ),
            )
            self._con.commit()
        return receipt_id

    def get_stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "sessions": int(self._con.execute("SELECT COUNT(*) FROM bridge_sessions").fetchone()[0]),
                "mappings": int(self._con.execute("SELECT COUNT(*) FROM bridge_mappings").fetchone()[0]),
                "active_nodes": int(self._con.execute("SELECT COUNT(*) FROM bridge_node_activation").fetchone()[0]),
                "briefings": int(self._con.execute("SELECT COUNT(*) FROM bridge_briefings").fetchone()[0]),
                "import_receipts": int(self._con.execute("SELECT COUNT(*) FROM bridge_import_receipts").fetchone()[0]),
            }
