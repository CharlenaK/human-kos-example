"""
title: Human KOS Chat Title Sync
author: Human KOS Phase 3 Reference Adapter
version: 0.2.0
license: MIT
description: Zero-fork Open WebUI v0.14.3 Event Function. Listens to chat.updated on the official event bus and reflects rename / generated-title changes into DB III through kos-engine. Folder status / priority / tag-color chat.updated events carry no title and are ignored. The optional attached badge (✦ ) is stripped before the title reaches DB III; the host title itself is never modified.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field

SOURCE_CLIENT = "open_webui"
CHAT_UPDATED = "chat.updated"
_ATTACHED_TITLE_BADGE = "✦ "
_UNLISTED_CHAT_ID_PREFIXES = ("temporary:", "local:")
# Open WebUI 0.14.3 also emits chat.updated for folder status / priority and tag-colour
# changes. Those payloads carry no title and do not need a host title read or title-sync POST.
_NON_TITLE_UPDATE_KEYS = frozenset({"folder_id", "folder_status", "folder_priority", "tag"})


def _canonical_title(title: Any) -> str:
    """Strip the optional Open WebUI attached badge; DB III stores the clean title."""
    value = str(title or "").strip()
    while value.startswith(_ATTACHED_TITLE_BADGE):
        value = value[len(_ATTACHED_TITLE_BADGE):].lstrip()
    if value == _ATTACHED_TITLE_BADGE.strip():
        value = ""
    return value


class Event:
    class Valves(BaseModel):
        kos_api_url: str = Field(
            default="http://127.0.0.1:8787",
            description=(
                "kos-engine HTTP API base URL, as seen FROM Open WebUI's own process. "
                "Docker Desktop: use http://host.docker.internal:8787"
            ),
        )
        sync_on_chat_updated: bool = Field(
            default=True,
            description="Reflect Open WebUI chat title changes into DB III via the event bus.",
        )
        timeout_seconds: float = Field(default=8.0, ge=1.0, le=60.0)

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client

    async def _request(self, method: str, path: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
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
        except Exception as exc:  # the event bus swallows handler errors; keep a visible trace
            print(f"[human-kos] chat title sync failed for {url}: {exc}")
            return None

    @staticmethod
    def _is_non_title_update(payload: Dict[str, Any]) -> bool:
        """True for the metadata-only chat.updated events added by Open WebUI 0.14.3."""
        data = payload.get("data")
        return isinstance(data, dict) and bool(data) and set(data).issubset(_NON_TITLE_UPDATE_KEYS)

    @staticmethod
    def _chat_id(payload: Dict[str, Any]) -> str:
        subject = payload.get("subject") or {}
        if isinstance(subject, dict) and subject.get("id") and subject.get("type") in (None, "chat"):
            return str(subject["id"])
        data = payload.get("data") or {}
        if isinstance(data, dict) and data.get("chat_id"):
            return str(data["chat_id"])
        return ""

    async def _host_chat_title(self, chat_id: str) -> Optional[str]:
        """Read the current host title, so an out-of-order event cannot write a stale name."""
        if not chat_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
            return None
        try:
            from open_webui.models.chats import Chats  # type: ignore[import-not-found]

            title = await Chats.get_chat_title_by_id(chat_id)
        except Exception:
            return None
        if isinstance(title, str):
            canonical = _canonical_title(title)
            if canonical:
                return canonical
        return None

    async def event(
        self,
        event: Optional[Dict[str, Any]] = None,
        __event_name__: Optional[str] = None,
        **_: Any,
    ) -> None:
        payload = event or {}
        name = __event_name__ or str(payload.get("event") or "")
        if name != CHAT_UPDATED or not self.valves.sync_on_chat_updated:
            return
        if self._is_non_title_update(payload):
            return
        chat_id = self._chat_id(payload)
        if not chat_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
            return
        title = await self._host_chat_title(chat_id)
        if not title:
            return
        await self._request(
            "POST",
            "/v1/bridge/sessions/title-sync",
            json={
                "source_client": SOURCE_CLIENT,
                "items": [{"external_session_id": chat_id, "title": title}],
            },
        )


def event_handler() -> List[Callable[..., Awaitable[None]]]:
    """Expose the bound handler for adapters that wire events without the class loader."""
    return [Event().event]
