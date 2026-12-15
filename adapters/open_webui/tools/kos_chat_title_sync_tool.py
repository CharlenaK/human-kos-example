"""
title: Human KOS Open WebUI Sync
author: Human KOS Phase 3 Reference Adapter
version: 0.2.0
license: MIT
description: Zero-fork Open WebUI v0.14.0 Tool backing periodic DB III reconciliation. sync_chat_titles reads a lightweight (id,title) index and queries Open WebUI chats in bounded IN batches; sync_owui_projections reconciles five-facet KOS tags from DB III mappings, removes extra KOS tags, and cleans orphaned KOS tags/StatusHistory for chats whose DB III record was deleted. Non-KOS tags and DB III anchors are never modified by projection reconciliation.
"""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field

SOURCE_CLIENT = "open_webui"
_ATTACHED_TITLE_BADGE = "✦ "
_UNLISTED_CHAT_ID_PREFIXES = ("temporary:", "local:")

# KOS owns these five facet-prefixed Open WebUI tags. The projection is derived from
# DB III mappings; non-KOS tags are always preserved by the reconciler.
_FACET_TAG_META: Dict[str, Tuple[str, str]] = {
    "DOMAIN": ("域·", "blue"),
    "ACTIVITY": ("活·", "green"),
    "PROCESS": ("法·", "teal"),
    "ARTIFACT": ("物·", "amber"),
    "STANCE": ("姿·", "violet"),
}
_KOS_TAG_PREFIXES: Tuple[str, ...] = tuple(prefix for prefix, _ in _FACET_TAG_META.values())

# Keep this in sync with kos_attach_filter.py / kos_auto_attach_action.py so an orphaned
# status trail written by any older adapter build is still recognised here.
_KOS_STATUS_FLAG = "kos_auto_attach"
_LEGACY_KOS_STATUS_PREFIXES: Tuple[str, ...] = (
    "KOS 自主挂载",
    "KOS 自动挂载失败",
    "初筛完成：",
    "单分面检索 ",
    "逐层下钻 ",
    "子树递归 ",
    "已自动挂载",
    "已撤销该会话的 KOS 挂载",
    "正在校验 L1 节点并写入 DB III",
    "已撤销挂载：",
    "DB III 无待清理记录",
    "请指定要清理的 session_uid",
    "对账完成：",
    "无法读取本会话",
    "当前会话为空",
    "正在检索 Human KOS",
    "已注入五维隔离候选池",
    "已静默预挂载",
    "Human KOS 会话已挂载",
    "Human KOS：",
)
_KOS_LEGACY_STATUS_RE = re.compile(
    r"^(?:已挂载 \d+ 个五维锚点至 DB III|发现 \d+ 条待清理会话|"
    r"已清理 \d+ 条待清理会话|已删除 \d+ 条会话)"
)
_REVOCATION_NOTE = "已撤销该会话的 KOS 挂载"


def _canonical_title(title: Any) -> str:
    """Strip the optional Open WebUI attached badge; DB III stores the clean title."""
    value = str(title or "").strip()
    while value.startswith(_ATTACHED_TITLE_BADGE):
        value = value[len(_ATTACHED_TITLE_BADGE):].lstrip()
    if value == _ATTACHED_TITLE_BADGE.strip():
        value = ""
    return value


def _chunks(items: List[str], size: int) -> Iterable[List[str]]:
    step = max(1, int(size))
    for start in range(0, len(items), step):
        yield items[start:start + step]


def _is_kos_status_entry(entry: Any) -> bool:
    """True for a status entry written by a KOS mount (flagged or legacy wording)."""
    if not isinstance(entry, dict):
        return False
    if entry.get(_KOS_STATUS_FLAG) is True:
        return True
    description = entry.get("description")
    if not isinstance(description, str):
        return False
    return (
        any(description.startswith(prefix) for prefix in _LEGACY_KOS_STATUS_PREFIXES)
        or bool(_KOS_LEGACY_STATUS_RE.match(description))
    )


def _format_kos_tag_specs(mappings: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Map DB III mappings to deduplicated (Open WebUI tag name, palette color) pairs."""
    specs: List[Tuple[str, str]] = []
    seen: set = set()
    for binding in mappings:
        if not isinstance(binding, dict):
            continue
        facet = str(binding.get("facet_type") or "").strip().upper()
        meta = _FACET_TAG_META.get(facet)
        if not meta:
            continue
        prefix, color = meta
        raw_label = str(binding.get("canonical_label") or binding.get("node_id") or "").strip()
        label = re.sub(r"\s+", "_", raw_label)
        if not label:
            continue
        tag_name = f"{prefix}{label}"
        key = tag_name.lower()
        if key in seen:
            continue
        seen.add(key)
        specs.append((tag_name, color))
    return specs


def _non_kos_names(names: Iterable[str]) -> List[str]:
    return [name for name in dict.fromkeys(str(n) for n in names if str(n)) if not name.startswith(_KOS_TAG_PREFIXES)]


def _merge_kos_tags(current_names: Iterable[str], desired_kos_names: Iterable[str]) -> List[str]:
    """Preserve every non-KOS tag and replace the KOS-owned set in one write."""
    desired = list(dict.fromkeys(str(n) for n in desired_kos_names if str(n)))
    return list(dict.fromkeys([*_non_kos_names(current_names), *desired]))


def plan_projection_changes(
    sessions: List[Dict[str, Any]],
    tags_by_chat: Dict[str, List[str]],
    owned_chat_ids: Iterable[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Plan session tag reconciliation and orphan-projection cleanup without writing.

    Returns (session_changes, orphan_chats). A session change carries the merged tag list
    and palette specs; an orphan chat carries the names to keep. A session is never
    re-projected unless its KOS-owned tag set differs from its DB III mappings.
    """
    owned = {str(c) for c in (owned_chat_ids or [])}
    mounted: set = set()
    valid_sessions: List[Dict[str, Any]] = []
    for session in sessions or []:
        if not isinstance(session, dict):
            continue
        chat_id = str(session.get("external_session_id") or "").strip()
        if not chat_id:
            continue
        mounted.add(chat_id)
        valid_sessions.append(session)

    session_changes: List[Dict[str, Any]] = []
    for session in valid_sessions:
        chat_id = str(session.get("external_session_id") or "").strip()
        if chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES) or chat_id not in owned:
            continue
        raw_current = (tags_by_chat or {}).get(chat_id) or []
        current = [str(n) for n in raw_current if str(n)] if isinstance(raw_current, list) else []
        specs = _format_kos_tag_specs(session.get("mappings") or [])
        desired = [name for name, _ in specs]
        current_kos = [n for n in current if n.startswith(_KOS_TAG_PREFIXES)]
        if set(current_kos) == set(desired):
            continue
        session_changes.append(
            {
                "chat_id": chat_id,
                "current_names": current,
                "desired_specs": specs,
                "merged_names": _merge_kos_tags(current, desired),
                "tags_added": [n for n in desired if n not in current_kos],
                "tags_removed": [n for n in current_kos if n not in desired],
            }
        )
    session_changes.sort(key=lambda item: item["chat_id"])

    orphan_chats: List[Dict[str, Any]] = []
    for chat_id, raw_current in (tags_by_chat or {}).items():
        chat_id = str(chat_id or "")
        if not chat_id or chat_id in mounted or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
            continue
        current = [str(n) for n in raw_current if str(n)] if isinstance(raw_current, list) else []
        current_kos = [n for n in current if n.startswith(_KOS_TAG_PREFIXES)]
        if not current_kos:
            continue
        orphan_chats.append(
            {
                "chat_id": chat_id,
                "current_names": current,
                "merged_names": _merge_kos_tags(current, []),
                "tags_removed": current_kos,
            }
        )
    orphan_chats.sort(key=lambda item: item["chat_id"])
    return session_changes, orphan_chats


def plan_title_changes(
    index_entries: List[Dict[str, Any]],
    host_titles: Dict[str, Optional[str]],
) -> Tuple[List[Dict[str, Any]], int]:
    """Linear plan over DB III title-index entries and an already-fetched host title map.

    One session may be addressable through its primary id and R4 aliases. Prefer the
    primary id if its chat still exists, otherwise the first alias with a host row.
    Returns the change list and the number of sessions matched to a host chat.
    """
    # session_uid -> (is_primary, external_id, canonical title, host title)
    chosen: Dict[str, Tuple[int, str, str]] = {}
    matched: set = set()
    for entry in index_entries:
        if not isinstance(entry, dict):
            continue
        session_uid = str(entry.get("session_uid") or "")
        external_id = str(entry.get("external_session_id") or "")
        if not session_uid or not external_id or external_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
            continue
        if external_id not in host_titles:
            continue
        host_title = host_titles.get(external_id)
        if not isinstance(host_title, str):
            continue
        canonical = _canonical_title(host_title)
        if not canonical:
            continue
        matched.add(session_uid)
        priority = 0 if not entry.get("is_alias") else 1
        key = (priority, external_id)
        current = chosen.get(session_uid)
        if current is not None and (current[0], current[1]) <= key:
            continue
        chosen[session_uid] = (priority, external_id, canonical)

    # Stored title is identical on every alias entry; read it from the first entry.
    stored_by_uid: Dict[str, str] = {}
    for entry in index_entries:
        if isinstance(entry, dict) and entry.get("session_uid"):
            stored_by_uid.setdefault(str(entry["session_uid"]), str(entry.get("title") or ""))

    changes: List[Dict[str, Any]] = []
    for session_uid, (_priority, external_id, canonical) in chosen.items():
        if stored_by_uid.get(session_uid) == canonical:
            continue
        changes.append(
            {
                "session_uid": session_uid,
                "external_session_id": external_id,
                "title": canonical,
            }
        )
    changes.sort(key=lambda item: item["session_uid"])
    return changes, len(matched)


class _OpenWebUIProjectionHost:
    """Narrow Open WebUI ORM bridge used by the periodic projection reconciler."""

    async def load_user_chat_tags(self, user_id: str) -> Dict[str, List[str]]:
        from open_webui.internal.db import get_async_db_context  # type: ignore[import-not-found]
        from open_webui.models.tags import ResourceTag, Tag  # type: ignore[import-not-found]
        from sqlalchemy import and_, select  # type: ignore[import-not-found]

        tags_by_chat: Dict[str, List[str]] = {}
        async with get_async_db_context() as session:
            result = await session.execute(
                select(ResourceTag.resource_id, Tag.name)
                .join(
                    Tag,
                    and_(Tag.id == ResourceTag.tag_id, Tag.user_id == ResourceTag.user_id),
                )
                .where(ResourceTag.resource_type == "chat", ResourceTag.user_id == user_id)
            )
            for resource_id, name in result.all():
                if name:
                    tags_by_chat.setdefault(str(resource_id), []).append(str(name))
        return tags_by_chat

    async def load_owned_chat_ids(self, user_id: str, chat_ids: List[str]) -> set:
        from open_webui.internal.db import get_async_db_context  # type: ignore[import-not-found]
        from open_webui.models.chats import Chat  # type: ignore[import-not-found]
        from sqlalchemy import select  # type: ignore[import-not-found]

        owned: set = set()
        ordered = sorted({str(chat_id) for chat_id in chat_ids if chat_id})
        if not ordered:
            return owned
        async with get_async_db_context() as session:
            for batch in _chunks(ordered, 400):
                result = await session.execute(
                    select(Chat.id).where(Chat.id.in_(batch), Chat.user_id == user_id)
                )
                owned.update(str(row[0]) for row in result.all())
        return owned

    async def apply_session_tags(
        self,
        chat_id: str,
        merged_names: List[str],
        desired_specs: List[Tuple[str, str]],
        user_id: str,
    ) -> None:
        from open_webui.models.tags import Tags  # type: ignore[import-not-found]

        await Tags.set_resource_tags("chat", chat_id, list(merged_names), user_id)
        for name, color in desired_specs:
            try:
                await Tags.update_tag_color_by_name_and_user_id(name, user_id, color)
            except Exception:
                pass

    async def revoke_orphan_chat(
        self,
        chat_id: str,
        current_names: List[str],
        user_id: str,
    ) -> Dict[str, int]:
        from open_webui.models.chat_messages import ChatMessages  # type: ignore[import-not-found]
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
        from open_webui.models.tags import Tags  # type: ignore[import-not-found]

        kept = _non_kos_names(current_names)
        kos_names = [name for name in current_names if str(name).startswith(_KOS_TAG_PREFIXES)]
        summary = {
            "tags_removed": 0,
            "status_messages": 0,
            "title_unbadged": 0,
        }
        if kos_names:
            await Tags.set_resource_tags("chat", chat_id, kept, user_id)
            summary["tags_removed"] = len(kos_names)

        try:
            messages_map = await ChatMessages.get_messages_map_by_chat_id(chat_id) or {}
        except Exception:
            messages_map = {}
        for message_id, message in messages_map.items():
            if not isinstance(message, dict):
                continue
            history = message.get("statusHistory")
            if not isinstance(history, list) or not history:
                continue
            kept_history = [entry for entry in history if not _is_kos_status_entry(entry)]
            if len(kept_history) == len(history):
                continue
            kept_history.append(
                {"description": _REVOCATION_NOTE, "done": True, _KOS_STATUS_FLAG: True}
            )
            try:
                await Chats.upsert_message_to_chat_by_id_and_message_id(
                    chat_id, message_id, {"statusHistory": kept_history}
                )
                summary["status_messages"] += 1
            except Exception:
                continue

        try:
            title = await Chats.get_chat_title_by_id(chat_id)
            badge = _ATTACHED_TITLE_BADGE.strip()
            if isinstance(title, str) and badge and title.startswith(badge):
                new_title = title[len(badge):].strip()
                if new_title:
                    updated = await Chats.update_chat_title_by_id(chat_id, new_title)
                    if updated is not None:
                        summary["title_unbadged"] = 1
        except Exception:
            pass
        return summary


class Tools:
    class Valves(BaseModel):
        kos_api_url: str = Field(
            default="http://127.0.0.1:8787",
            description=(
                "kos-engine HTTP API base URL, as seen FROM Open WebUI's own process. "
                "Docker Desktop: use http://host.docker.internal:8787"
            ),
        )
        batch_size: int = Field(
            default=400,
            ge=1,
            le=1000,
            description="Ids per Open WebUI title query (bounds SQLite/Postgres IN parameters).",
        )
        push_batch_size: int = Field(
            default=1000,
            ge=1,
            le=5000,
            description="Title updates per kos-engine title-sync request.",
        )
        timeout_seconds: float = Field(default=30.0, ge=2.0, le=180.0)

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        host_title_reader: Optional[Callable[[List[str]], Awaitable[Dict[str, Optional[str]]]]] = None,
        projection_host: Optional[Any] = None,
    ) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client
        self._injected_host_title_reader = host_title_reader
        self._projection_host = projection_host

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        base = self.valves.kos_api_url.rstrip("/")
        url = f"{base}{path}"
        try:
            if self._injected_client is not None:
                resp = await self._injected_client.request(method, url, **kwargs)
            else:
                async with httpx.AsyncClient(timeout=self.valves.timeout_seconds) as client:
                    resp = await client.request(method, url, **kwargs)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            print(f"[human-kos] title sync request failed for {url}: {exc}")
            return None

    async def _fetch_host_titles(self, chat_ids: List[str]) -> Dict[str, Optional[str]]:
        """Read Open WebUI chat titles in bounded IN queries; never loads message bodies."""
        if self._injected_host_title_reader is not None:
            return await self._injected_host_title_reader(chat_ids)
        try:
            from open_webui.internal.db import get_async_db_context  # type: ignore[import-not-found]
            from open_webui.models.chats import Chat  # type: ignore[import-not-found]
            from sqlalchemy import select  # type: ignore[import-not-found]
        except Exception:
            return {}
        titles: Dict[str, Optional[str]] = {}
        try:
            async with get_async_db_context() as session:
                for batch in _chunks(chat_ids, self.valves.batch_size):
                    result = await session.execute(select(Chat.id, Chat.title).where(Chat.id.in_(batch)))
                    for chat_id, title in result.all():
                        titles[str(chat_id)] = title if isinstance(title, str) else None
        except Exception as exc:
            print(f"[human-kos] title sync host query failed: {exc}")
        return titles

    async def _push_titles(self, changes: List[Dict[str, Any]]) -> Dict[str, int]:
        updated = 0
        missing = 0
        for batch in _chunks(changes, self.valves.push_batch_size):
            response = await self._request(
                "POST",
                "/v1/bridge/sessions/title-sync",
                json={"source_client": SOURCE_CLIENT, "items": batch},
            )
            if not isinstance(response, dict):
                continue
            updated += int(response.get("updated") or 0)
            missing += int(response.get("missing") or 0)
        return {"updated": updated, "missing": missing}

    async def sync_chat_titles(self, dry_run: bool = False) -> str:
        """Reconcile DB III session titles with the current Open WebUI chat titles.

        Reads a lightweight id/title index from kos-engine, fetches only those chat titles
        from Open WebUI in bounded IN batches, and pushes only the changed titles back.
        Existing DB III rows are updated; no rows are created for unmounted chats.

        Args:
            dry_run: When true, compute and return the plan without writing DB III.
        """
        index_response = await self._request(
            "GET",
            "/v1/bridge/sessions/title-index",
            params={"source_client": SOURCE_CLIENT},
        )
        if not isinstance(index_response, dict):
            return json.dumps({"status": "error", "error": "kos-engine title index unavailable"}, ensure_ascii=False)
        entries = index_response.get("items") or []
        if not isinstance(entries, list) or not entries:
            return json.dumps(
                {"status": "ok", "scanned": 0, "queries": 0, "matched": 0, "changes": 0, "updated": 0},
                ensure_ascii=False,
            )

        chat_ids = sorted(
            {
                str(entry.get("external_session_id") or "")
                for entry in entries
                if isinstance(entry, dict)
                and str(entry.get("external_session_id") or "")
                and not str(entry.get("external_session_id") or "").startswith(_UNLISTED_CHAT_ID_PREFIXES)
            }
        )
        host_titles = await self._fetch_host_titles(chat_ids)
        changes, matched = plan_title_changes(entries, host_titles)
        queries = len(list(_chunks(chat_ids, self.valves.batch_size))) if chat_ids else 0
        summary: Dict[str, Any] = {
            "status": "ok",
            "scanned_sessions": len({str(e.get("session_uid")) for e in entries if isinstance(e, dict)}),
            "queried_ids": len(chat_ids),
            "queries": queries,
            "matched": matched,
            "changes": len(changes),
            "updated": 0,
            "missing": 0,
            "dry_run": bool(dry_run),
        }
        if dry_run or not changes:
            return json.dumps(summary, ensure_ascii=False)
        pushed = await self._push_titles(changes)
        summary["updated"] = pushed["updated"]
        summary["missing"] = pushed["missing"]
        return json.dumps(summary, ensure_ascii=False)

    async def sync_owui_projections(
        self,
        dry_run: bool = False,
        __user__: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Reconcile Open WebUI KOS tags and orphaned projections with DB III.

        For every DB III session owned by the current user, the five facet-prefixed
        Open WebUI tags are derived from the complete mapping set (non-KOS tags are
        always preserved). Chat ids that still carry KOS tags but no longer have a DB III
        row are cleaned: KOS tags are unlinked, the KOS StatusHistory trail is collapsed
        to a revocation note, and an attached title badge is removed. Aborts without
        writing if the DB III session list is unavailable or saturated.

        Args:
            dry_run: When true, compute and return the plan without changing Open WebUI.
        """
        user = __user__ if isinstance(__user__, dict) else {}
        user_id = str(user.get("id") or "").strip()
        if not user_id:
            return json.dumps(
                {"status": "error", "error": "current Open WebUI user id unavailable"},
                ensure_ascii=False,
            )

        sessions = await self._request(
            "GET",
            "/v1/bridge/sessions",
            params={"source_client": SOURCE_CLIENT, "limit": 500},
        )
        if not isinstance(sessions, list):
            return json.dumps(
                {"status": "error", "error": "kos-engine session list unavailable"},
                ensure_ascii=False,
            )
        if len(sessions) >= 500:
            return json.dumps(
                {
                    "status": "error",
                    "error": "kos-engine session list saturated (>=500); projection reconciler skipped",
                },
                ensure_ascii=False,
            )

        host = self._projection_host or _OpenWebUIProjectionHost()
        try:
            tags_by_chat = await host.load_user_chat_tags(user_id)
            chat_ids = [
                str(session.get("external_session_id") or "").strip()
                for session in sessions
                if isinstance(session, dict)
                and str(session.get("external_session_id") or "").strip()
                and not str(session.get("external_session_id") or "").startswith(
                    _UNLISTED_CHAT_ID_PREFIXES
                )
            ]
            owned_chat_ids = await host.load_owned_chat_ids(user_id, chat_ids)
        except Exception as exc:
            return json.dumps(
                {"status": "error", "error": f"Open WebUI projection host unavailable: {exc}"},
                ensure_ascii=False,
            )

        session_changes, orphan_chats = plan_projection_changes(
            sessions, tags_by_chat, owned_chat_ids
        )
        summary: Dict[str, Any] = {
            "status": "ok",
            "scanned_sessions": len(sessions),
            "owned_sessions": len(owned_chat_ids),
            "session_tag_changes": len(session_changes),
            "tags_added": sum(len(item["tags_added"]) for item in session_changes),
            "tags_removed": sum(len(item["tags_removed"]) for item in session_changes),
            "orphan_chats": len(orphan_chats),
            "orphan_chats_cleaned": 0,
            "orphan_tags_removed": 0,
            "orphan_status_messages_cleaned": 0,
            "orphan_titles_unbadged": 0,
            "dry_run": bool(dry_run),
        }
        if dry_run:
            return json.dumps(summary, ensure_ascii=False)

        errors: List[str] = []
        for change in session_changes:
            try:
                await host.apply_session_tags(
                    change["chat_id"],
                    change["merged_names"],
                    change["desired_specs"],
                    user_id,
                )
            except Exception as exc:
                errors.append(f"chat tags {change['chat_id']}: {exc}")

        for orphan in orphan_chats:
            try:
                result = await host.revoke_orphan_chat(
                    orphan["chat_id"], orphan["current_names"], user_id
                )
            except Exception as exc:
                errors.append(f"orphan cleanup {orphan['chat_id']}: {exc}")
                continue
            summary["orphan_chats_cleaned"] += 1
            summary["orphan_tags_removed"] += int(result.get("tags_removed") or 0)
            summary["orphan_status_messages_cleaned"] += int(
                result.get("status_messages") or 0
            )
            summary["orphan_titles_unbadged"] += int(result.get("title_unbadged") or 0)

        if errors:
            summary["status"] = "partial"
            summary["error_count"] = len(errors)
            summary["errors"] = errors[:5]
        return json.dumps(summary, ensure_ascii=False)
