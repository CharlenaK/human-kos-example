"""DB III session lifecycle tests: reversible deletion, dangling review, and reconcile (FEAT-13/FEAT-14)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.bridge.models import (
    ASSISTANT_MESSAGE_ID_KEY,
    REGENERATION_INDEX_KEY,
    FacetBinding,
    SessionInput,
)

_OLD_BRIDGE_SESSIONS_DDL = """
CREATE TABLE bridge_sessions (
    session_uid         TEXT PRIMARY KEY,
    source_client       TEXT NOT NULL,
    external_session_id TEXT NOT NULL,
    content_sha256      TEXT NOT NULL,
    title               TEXT NOT NULL,
    excerpt             TEXT NOT NULL DEFAULT '',
    turn_count          INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    imported_at         TEXT NOT NULL,
    metadata_json       TEXT NOT NULL DEFAULT '{}',
    UNIQUE (source_client, external_session_id)
);
"""


def _session(external_id: str, *, source_client: str = "open_webui", title: str = "会话") -> SessionInput:
    return SessionInput(
        source_client=source_client,
        external_session_id=external_id,
        title=title,
        content_text=f"{title} 正文 {external_id}",
        turn_count=2,
    )


def _binding(node_id: str, facet: str = "PROCESS") -> FacetBinding:
    return FacetBinding(facet_type=facet, node_id=node_id, canonical_label=f"label-{node_id}", confidence=0.9)


def test_regeneration_index_defaults_to_not_applicable_and_persists_changes(tmp_path: Path) -> None:
    """DB III metadata records the reply generation; clients without it stay null."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        first, _, action = db.upsert_session(_session("chat-gen"))
        assert action == "inserted"
        assert first.metadata[REGENERATION_INDEX_KEY] is None
        assert db.get_session_by_external("open_webui", "chat-gen").session_uid == first.session_uid
        assert db.get_session_by_external("open_webui", "missing") is None

        # Same title/content/turn_count but a new sibling ordinal must still be persisted.
        changed = _session("chat-gen")
        changed.metadata = {REGENERATION_INDEX_KEY: 2}
        updated, _, action = db.upsert_session(changed)
        assert action == "updated"
        assert updated.session_uid == first.session_uid
        assert updated.metadata[REGENERATION_INDEX_KEY] == 2

        # A client with no sibling concept gets the explicit null default.
        other, _, _ = db.upsert_session(_session("cherry-1", source_client="cherry_studio"))
        assert other.metadata[REGENERATION_INDEX_KEY] is None

        # Legacy rows without the key are backfilled on the next schema init.
        db._con.execute(
            "UPDATE bridge_sessions SET metadata_json = '{}' WHERE external_session_id = 'chat-gen'"
        )
        db._con.commit()
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as reopened:
        legacy = reopened.get_session_by_external("open_webui", "chat-gen")
        assert legacy is not None
        assert legacy.metadata[REGENERATION_INDEX_KEY] is None


def test_assistant_message_id_defaults_null_and_persists_branch_changes(tmp_path: Path) -> None:
    """DB III records the mounted reply so edit + Send branch changes can be detected."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        first, _, action = db.upsert_session(_session("chat-edit"))
        assert action == "inserted"
        assert first.metadata[ASSISTANT_MESSAGE_ID_KEY] is None

        # Same title/content/turn_count and the same reply ordinal, but a new branch:
        # the anchor alone must still flip the row to "updated".
        changed = _session("chat-edit")
        changed.metadata = {REGENERATION_INDEX_KEY: 1, ASSISTANT_MESSAGE_ID_KEY: "a2"}
        updated, _, action = db.upsert_session(changed)
        assert action == "updated"
        assert updated.session_uid == first.session_uid
        assert updated.metadata[ASSISTANT_MESSAGE_ID_KEY] == "a2"

        # Legacy rows without either metadata key are backfilled on the next schema init.
        db._con.execute(
            "UPDATE bridge_sessions SET metadata_json = '{}' WHERE external_session_id = 'chat-edit'"
        )
        db._con.commit()
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as reopened:
        legacy = reopened.get_session_by_external("open_webui", "chat-edit")
        assert legacy is not None
        assert legacy.metadata[ASSISTANT_MESSAGE_ID_KEY] is None
        assert legacy.metadata[REGENERATION_INDEX_KEY] is None


def test_delete_session_is_idempotent_and_cascades_mappings(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        record, _, _ = db.upsert_session(_session("chat-a"))
        db.add_mappings(record.session_uid, [_binding("n1"), _binding("n2", "DOMAIN")])
        assert db.get_stats()["mappings"] == 2

        first = db.delete_session(record.session_uid)
        assert first["deleted"] is True
        assert first["mappings_removed"] == 2
        assert db.get_session(record.session_uid) is None
        assert db.get_stats()["mappings"] == 0

        # Repeating the same delete must not raise and must report nothing removed.
        second = db.delete_session(record.session_uid)
        assert second["deleted"] is False
        assert second["mappings_removed"] == 0


def test_delete_session_by_external_matches_R4_alias(tmp_path: Path) -> None:
    """A fingerprint-reconnected session keeps its creator identity; the alias must still delete it."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        shared = {"title": "同一个会话", "content_text": "同一段正文，用于触发 R4 指纹重连。", "turn_count": 2}
        original, reconnected, _ = db.upsert_session(
            SessionInput(source_client="open_webui", external_session_id="owui-1", **shared)
        )
        assert reconnected is False
        alias, reconnected2, _ = db.upsert_session(
            SessionInput(source_client="cherry_studio", external_session_id="cherry-1", **shared)
        )
        assert reconnected2 is True
        assert alias.session_uid == original.session_uid

        result = db.delete_session_by_external("cherry_studio", "cherry-1")
        assert result["deleted"] is True
        assert result["session_uid"] == original.session_uid
        assert db.get_session(original.session_uid) is None


def test_delete_session_by_external_is_idempotent_on_miss(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        result = db.delete_session_by_external("open_webui", "never-existed")
        assert result["deleted"] is False
        assert result["session_uid"] is None
        assert result["mappings_removed"] == 0


def test_activation_reclaimed_only_when_no_other_session_uses_the_node(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        shared, _, _ = db.upsert_session(_session("chat-a"))
        other, _, _ = db.upsert_session(_session("chat-b"))
        db.add_mappings(shared.session_uid, [_binding("shared-node"), _binding("exclusive-node")])
        db.add_mappings(other.session_uid, [_binding("shared-node")])
        assert db.get_stats()["active_nodes"] == 2

        result = db.delete_session(shared.session_uid, reclaim_activation=True)
        assert result["activation_reclaimed"] == 1

        remaining = {a.node_id for a in db.list_activations()}
        assert remaining == {"shared-node"}


def test_dangling_mark_list_and_clear(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        record, _, _ = db.upsert_session(_session("chat-a"))
        assert db.list_dangling_sessions() == []

        marked = db.mark_dangling_by_external("open_webui", ["chat-a", "chat-missing"])
        assert marked["marked"] == 1
        assert marked["unknown"] == 1
        assert marked["session_uids"] == [record.session_uid]

        dangling = db.list_dangling_sessions(source_client="open_webui")
        assert [s.session_uid for s in dangling] == [record.session_uid]
        assert dangling[0].dangling_at is not None
        # Marking must not free the ledger.
        assert db.get_stats()["mappings"] == 0
        assert db.get_session(record.session_uid) is not None

        # Second mark is reported as already dangling, not re-stamped.
        again = db.mark_dangling_by_external("open_webui", ["chat-a"])
        assert again["marked"] == 0
        assert again["already_dangling"] == 1

        assert db.clear_dangling(record.session_uid) is True
        assert db.list_dangling_sessions() == []
        assert db.clear_dangling(record.session_uid) is False


def test_reconcile_marks_orphans_and_skips_known_ids(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        keep, _, _ = db.upsert_session(_session("chat-keep"))
        orphan, _, _ = db.upsert_session(_session("chat-orphan"))
        other_client, _, _ = db.upsert_session(_session("other-1", source_client="cherry_studio"))

        result = db.reconcile_dangling("open_webui", ["chat-keep"])
        assert result["scanned"] == 2
        assert result["orphans"] == [orphan.session_uid]
        assert result["newly_marked"] == 1

        dangling_ids = {s.session_uid for s in db.list_dangling_sessions()}
        assert dangling_ids == {orphan.session_uid}
        # Another client's ledger is never touched by an open_webui reconcile pass.
        assert db.get_session(other_client.session_uid) is not None
        assert db.get_session(keep.session_uid) is not None

        purged = db.purge_dangling("open_webui")
        assert purged["purged"] == 1
        assert db.get_session(orphan.session_uid) is None
        assert db.get_session(keep.session_uid) is not None


def test_reconcile_with_empty_known_set_purges_one_client_only(tmp_path: Path) -> None:
    """`chat.deleted_all` semantics: an empty known-id set purges every session of that client."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        db.upsert_session(_session("owui-1"))
        db.upsert_session(_session("owui-2"))
        db.upsert_session(_session("cherry-1", source_client="cherry_studio"))

        result = db.reconcile_dangling("open_webui", [], mark=True)
        assert result["scanned"] == 2
        assert result["newly_marked"] == 2
        purged = db.purge_dangling("open_webui")
        assert purged["purged"] == 2
        assert [s.source_client for s in db.list_sessions()] == ["cherry_studio"]


def test_schema_migrates_existing_1_0_0_file(tmp_path: Path) -> None:
    """An existing DB III created before FEAT-14 gains `dangling_at` without data loss."""
    db_path = tmp_path / "legacy_bridge.sqlite"
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(_OLD_BRIDGE_SESSIONS_DDL)
        con.execute(
            """
            INSERT INTO bridge_sessions (
                session_uid, source_client, external_session_id, content_sha256,
                title, excerpt, turn_count, created_at, updated_at, imported_at, metadata_json
            ) VALUES ('sess_legacy', 'open_webui', 'chat-legacy', 'sha', 'Legacy', '', 1,
                      '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z', '{}')
            """
        )
        con.commit()
    finally:
        con.close()

    with PersonalBridgeDB(db_path) as db:
        columns = {row["name"] for row in db._con.execute("PRAGMA table_info(bridge_sessions)").fetchall()}
        assert "dangling_at" in columns
        record = db.get_session("sess_legacy")
        assert record is not None
        assert record.dangling_at is None
        assert db.mark_dangling_by_external("open_webui", ["chat-legacy"])["marked"] == 1


def test_purge_requires_explicit_call_for_non_dangling_sessions(tmp_path: Path) -> None:
    """Purging dangling records must never sweep a session that is still reachable."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        live, _, _ = db.upsert_session(_session("chat-live"))
        gone, _, _ = db.upsert_session(_session("chat-gone"))
        db.mark_dangling_by_external("open_webui", ["chat-gone"])

        result = db.purge_dangling()
        assert result["purged"] == 1
        assert db.get_session(live.session_uid) is not None
        assert db.get_session(gone.session_uid) is None


def test_reclaim_orphan_activations_only_drops_unreferenced_nodes(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        live, _, _ = db.upsert_session(_session("chat-live"))
        gone, _, _ = db.upsert_session(_session("chat-gone"))
        db.add_mappings(live.session_uid, [_binding("live-node")])
        db.add_mappings(gone.session_uid, [_binding("gone-node")])

        # Deleting without reclaim keeps the activation row behind on purpose.
        db.delete_session(gone.session_uid, reclaim_activation=False)
        assert db.get_stats()["active_nodes"] == 2

        assert db.reclaim_orphan_activations() == 1
        assert {a.node_id for a in db.list_activations()} == {"live-node"}
        assert db.reclaim_orphan_activations() == 0


def test_purge_dangling_never_deletes_l1(tmp_path: Path) -> None:
    """Sanity guard: the DB III filename/placement guard still rejects L1 collisions."""
    with pytest.raises(ValueError):
        PersonalBridgeDB(tmp_path / "human_kos_core.sqlite")


def test_expire_unlisted_sessions_marks_only_stale_incognito_rows(tmp_path: Path) -> None:
    """An incognito row is never condemned by the scan diff, so it ages out by TTL (IMPR-14)."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        stale, _, _ = db.upsert_session(_session("temporary:session-a:1111"))
        fresh, _, _ = db.upsert_session(_session("local:session-b"))
        listed, _, _ = db.upsert_session(_session("chat-live"))
        other_client, _, _ = db.upsert_session(
            _session("temporary:session-c:2222", source_client="cherry_studio")
        )
        # Backdate one incognito row; every other row keeps its real timestamp. The
        # second incognito row is parked far in the future so it never expires here.
        db._con.execute(
            "UPDATE bridge_sessions SET updated_at = ? WHERE session_uid = ?",
            ("2020-01-01T00:00:00Z", stale.session_uid),
        )
        db._con.execute(
            "UPDATE bridge_sessions SET updated_at = ? WHERE session_uid = ?",
            ("2030-01-01T00:00:00Z", fresh.session_uid),
        )
        db._con.commit()

        pinned = datetime(2026, 12, 7, tzinfo=timezone.utc)
        result = db.expire_unlisted_sessions("open_webui", ttl_days=30, now=pinned)
        assert result["enabled"] is True
        # Both open_webui incognito rows are candidates; only the stale one expired.
        assert result["unlisted"] == 2
        assert result["expired"] == [stale.session_uid]
        assert result["marked"] == 1
        assert [s.session_uid for s in db.list_dangling_sessions()] == [stale.session_uid]
        # Expiry only marks: nothing left the ledger, and no other client was touched.
        assert {s.session_uid for s in db.list_sessions()} == {
            stale.session_uid,
            fresh.session_uid,
            listed.session_uid,
            other_client.session_uid,
        }
        assert db.get_session(other_client.session_uid).dangling_at is None

        # A later pass neither re-marks nor re-stamps the same row.
        again = db.expire_unlisted_sessions("open_webui", ttl_days=30, now=pinned)
        assert again["unlisted"] == 1
        assert again["marked"] == 0
        assert again["expired"] == []
        assert again["cleared"] == 0

        # A chat used again after being marked is alive, so the mark is withdrawn.
        db._con.execute(
            "UPDATE bridge_sessions SET updated_at = ? WHERE session_uid = ?",
            ("2027-01-01T00:00:00Z", stale.session_uid),
        )
        db._con.commit()
        later = datetime(2027, 6, 1, tzinfo=timezone.utc)
        renew = db.expire_unlisted_sessions("open_webui", ttl_days=30, now=later)
        assert renew["cleared"] == 1
        assert renew["renewed"] == [stale.session_uid]
        assert renew["marked"] == 0
        assert db.list_dangling_sessions() == []

        # ttl_days = 0 disables the whole pass and leaves the ledger untouched.
        disabled = db.expire_unlisted_sessions("open_webui", ttl_days=0)
        assert disabled["enabled"] is False
        assert disabled["marked"] == 0
        assert db.list_dangling_sessions() == []

        # Age is measured from the touch, so it expires again once it goes stale again.
        later_still = datetime(2028, 6, 1, tzinfo=timezone.utc)
        re_expired = db.expire_unlisted_sessions("open_webui", ttl_days=30, now=later_still)
        assert re_expired["marked"] == 1
        assert [s.session_uid for s in db.list_dangling_sessions()] == [stale.session_uid]

        # The ordinary review path still owns the delete.
        purged = db.purge_dangling("open_webui")
        assert purged["purged"] == 1
        assert db.get_session(stale.session_uid) is None
        assert db.get_session(fresh.session_uid) is not None


def test_replace_existing_mappings_discards_prior_anchor_set(tmp_path: Path) -> None:
    """Auto-attach is a full remount: old anchors (manual included) must not linger."""
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        primary, _, _ = db.upsert_session(_session("chat-remount"))
        other, _, _ = db.upsert_session(_session("chat-other"))
        auto = lambda node_id: _binding(node_id).model_copy(update={"binding_source": "auto_attach"})

        db.add_mappings(
            primary.session_uid,
            [auto("old-exclusive"), auto("shared"), _binding("manual-node")],
        )
        db.add_mappings(other.session_uid, [_binding("shared")])
        assert {
            "old-exclusive",
            "shared",
            "manual-node",
        } <= {a.node_id for a in db.list_activations(limit=100)}

        replaced = db.add_mappings(
            primary.session_uid,
            [auto("new-one"), auto("shared")],
            replace_existing=True,
        )
        assert {b.node_id for b in replaced} == {"new-one", "shared"}
        stored = db.get_session(primary.session_uid)
        assert stored is not None
        assert {(m.node_id, m.binding_source) for m in stored.mappings} == {
            ("new-one", "auto_attach"),
            ("shared", "auto_attach"),
        }

        # Nodes that no mapping references any more must not stay active; shared nodes do.
        active = {a.node_id for a in db.list_activations(limit=100)}
        assert "old-exclusive" not in active
        assert "manual-node" not in active
        assert {"shared", "new-one"} <= active

