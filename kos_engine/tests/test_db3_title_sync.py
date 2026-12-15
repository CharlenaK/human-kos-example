"""DB III title canonicalization and title-only synchronization (schema 1.2.0)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from kos_engine.bridge.db import (
    PersonalBridgeDB,
    compute_content_sha256,
    compute_content_text_sha256,
    normalize_session_title,
)
from kos_engine.bridge.models import SessionInput


_OLD_1_1_DDL = """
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
    dangling_at         TEXT,
    UNIQUE (source_client, external_session_id)
);
"""


def _session(
    external_id: str,
    *,
    source_client: str = "open_webui",
    title: str = "标题",
    content_text: str = "正文",
    updated_at: str | None = None,
) -> SessionInput:
    return SessionInput(
        source_client=source_client,
        external_session_id=external_id,
        title=title,
        content_text=content_text,
        turn_count=2,
        updated_at=updated_at,
    )


def test_normalize_session_title_strips_repeated_open_webui_badge_only() -> None:
    assert normalize_session_title("open_webui", "✦ 拜占庭史") == "拜占庭史"
    assert normalize_session_title("open_webui", "✦ ✦ 拜占庭史") == "拜占庭史"
    assert normalize_session_title("open_webui", "中间 ✦ 保留") == "中间 ✦ 保留"
    assert normalize_session_title("cherry_studio", "✦ 自定义") == "✦ 自定义"
    assert normalize_session_title("open_webui", "✦ ") == ""


def test_title_badge_never_enters_db3_and_title_sync_is_title_only(tmp_path: Path) -> None:
    old_updated_at = "2026-12-01T00:00:00Z"
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        record, _, action = db.upsert_session(
            _session("chat-1", title="✦ 原始标题", content_text="一段独立正文", updated_at=old_updated_at)
        )
        assert action == "inserted"
        assert record.title == "原始标题"
        assert record.title_synced_at is not None
        assert record.content_text_sha256 == compute_content_text_sha256("一段独立正文")
        assert record.content_sha256 == compute_content_sha256("原始标题", "一段独立正文")

        # Re-attaching the same normalized title/content stays idempotent.
        again, _, action = db.upsert_session(
            _session("chat-1", title="原始标题", content_text="一段独立正文", updated_at=old_updated_at)
        )
        assert action == "unchanged"
        assert again.session_uid == record.session_uid

        db._con.execute(
            "UPDATE bridge_sessions SET title_synced_at = '2026-01-01T00:00:00Z' WHERE session_uid = ?",
            (record.session_uid,),
        )
        db._con.commit()
        before = db.get_session(record.session_uid)
        assert before is not None

        result = db.sync_session_titles(
            "open_webui",
            [{"external_session_id": "chat-1", "title": "✦ 新标题"}],
        )
        assert result["updated"] == 1
        assert result["missing"] == 0
        after = db.get_session(record.session_uid)
        assert after is not None
        assert after.title == "新标题"
        assert after.title_synced_at != before.title_synced_at
        assert after.title_synced_at is not None
        # A rename must not reorder the ledger or invalidate the content fingerprint.
        assert after.updated_at == before.updated_at
        assert after.content_sha256 == before.content_sha256
        assert after.content_text_sha256 == before.content_text_sha256
        assert after.metadata == before.metadata

        # A title ending in the badge but not starting with it is preserved.
        result = db.sync_session_titles(
            "open_webui",
            [{"session_uid": record.session_uid, "title": "标题 ✦ 保留"}],
        )
        assert result["updated"] == 1
        assert db.get_session(record.session_uid).title == "标题 ✦ 保留"

        # Same title is unchanged and does not refresh title_synced_at.
        synced_at = db.get_session(record.session_uid).title_synced_at
        result = db.sync_session_titles(
            "open_webui",
            [{"external_session_id": "chat-1", "title": "标题 ✦ 保留"}],
        )
        assert result["unchanged"] == 1
        assert result["updated"] == 0
        assert db.get_session(record.session_uid).title_synced_at == synced_at

        # A full re-attach that changes the title also stamps title_synced_at, while the
        # content-only fingerprint stays put.
        db._con.execute(
            "UPDATE bridge_sessions SET title_synced_at = '2026-01-01T00:00:00Z' WHERE session_uid = ?",
            (record.session_uid,),
        )
        db._con.commit()
        reattached, _, action = db.upsert_session(
            _session("chat-1", title="✦ 重挂标题", content_text="一段独立正文", updated_at=old_updated_at)
        )
        assert action == "updated"
        assert reattached.title == "重挂标题"
        assert reattached.title_synced_at != "2026-01-01T00:00:00Z"
        assert reattached.content_text_sha256 == before.content_text_sha256

        # Unknown ids are reported, never inserted.
        result = db.sync_session_titles("open_webui", [{"external_session_id": "missing", "title": "x"}])
        assert result["missing"] == 1
        assert result["updated"] == 0
        assert db.get_stats()["sessions"] == 1


def test_content_only_fingerprint_reconnects_after_a_rename(tmp_path: Path) -> None:
    with PersonalBridgeDB(tmp_path / "bridge.sqlite") as db:
        original, _, _ = db.upsert_session(
            _session("owui-1", title="原标题", content_text="跨客户端共享正文")
        )
        assert original.content_text_sha256 == compute_content_text_sha256("跨客户端共享正文")

        # Different title, same content: the content-only fingerprint still reconnects.
        alias, reconnected, action = db.upsert_session(
            _session(
                "cherry-1",
                source_client="cherry_studio",
                title="另一个标题",
                content_text="跨客户端共享正文",
            )
        )
        assert reconnected is True
        assert action == "updated"
        assert alias.session_uid == original.session_uid
        assert alias.title == "原标题"

        # The title index exposes both the creator id and the R4 alias.
        owui_entries = db.list_session_title_index("open_webui")
        cherry_entries = db.list_session_title_index("cherry_studio")
        assert [(e["external_session_id"], e["is_alias"]) for e in owui_entries] == [("owui-1", False)]
        assert [(e["external_session_id"], e["is_alias"]) for e in cherry_entries] == [("cherry-1", True)]

        # A title sync through the alias updates the shared session's title.
        result = db.sync_session_titles(
            "cherry_studio", [{"external_session_id": "cherry-1", "title": "樱桃标题"}]
        )
        assert result["updated"] == 1
        assert db.get_session(original.session_uid).title == "樱桃标题"


def test_schema_1_2_migration_adds_title_fields_and_cleans_badges(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(_OLD_1_1_DDL)
        con.execute(
            """
            INSERT INTO bridge_sessions (
                session_uid, source_client, external_session_id, content_sha256,
                title, excerpt, turn_count, created_at, updated_at, imported_at, metadata_json
            ) VALUES ('sess_legacy', 'open_webui', 'chat-legacy', 'old-sha',
                      '✦ 旧标题', '', 1,
                      '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z',
                      '2026-11-01T00:00:00Z', '{}')
            """
        )
        con.commit()
    finally:
        con.close()

    with PersonalBridgeDB(db_path) as db:
        columns = {str(r["name"]) for r in db._con.execute("PRAGMA table_info(bridge_sessions)").fetchall()}
        assert {"content_text_sha256", "title_synced_at"} <= columns
        assert db._con.execute("SELECT value FROM bridge_meta WHERE key='schema_version'").fetchone()[0] == "1.2.0"
        session = db.get_session_by_external("open_webui", "chat-legacy")
        assert session is not None
        assert session.title == "旧标题"
        assert session.title_synced_at is not None
        assert session.content_text_sha256 is None
        # The legacy title+content hash is not inventable from an old row (no content text).
        assert session.content_sha256 == "old-sha"

        # The migration is idempotent on repeated opens.
        before = db.get_session(session.session_uid).title_synced_at
        db._con.commit()
    with PersonalBridgeDB(db_path) as reopened:
        again = reopened.get_session_by_external("open_webui", "chat-legacy")
        assert again is not None
        assert again.title == "旧标题"
        assert again.title_synced_at == before
