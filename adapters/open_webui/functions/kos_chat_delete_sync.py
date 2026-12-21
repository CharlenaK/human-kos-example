"""
title: Human KOS DB III Chat Delete Sync
author: Human KOS Phase 3 Reference Adapter
version: 0.2.0
license: MIT
description: Zero-fork Open WebUI v0.14.3 Event Function. Listens to chat.deleted / chat.all_deleted on the official event bus and reflects the deletion into DB III (personal_bridge.sqlite) through kos-engine, so the personal ledger stops accumulating records whose source conversation is gone. The legacy chat.deleted_all alias is also accepted. Never modifies Open WebUI source.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field

SOURCE_CLIENT = "open_webui"
CHAT_DELETED = "chat.deleted"
# Open WebUI defines (and dispatches) chat.all_deleted. The old chat.deleted_all
# spelling exists only in LEGACY_EVENT_NAMES for webhook matching, so the event
# function never received it as __event_name__. Accept both spellings explicitly.
CHAT_DELETED_ALL = "chat.all_deleted"
LEGACY_CHAT_DELETED_ALL = "chat.deleted_all"
CHAT_DELETED_ALL_NAMES = (CHAT_DELETED_ALL, LEGACY_CHAT_DELETED_ALL)


class Event:
    class Valves(BaseModel):
        kos_api_url: str = Field(
            default="http://127.0.0.1:8787",
            description=(
                "kos-engine HTTP API base URL, as seen FROM Open WebUI's own process. "
                "Docker Desktop: use http://host.docker.internal:8787"
            ),
        )
        on_chat_deleted: str = Field(
            default="mark_dangling",
            description=(
                "What to do when one chat is deleted: mark_dangling (default, reversible, "
                "review later with /attach gc) | purge (delete DB III rows immediately) | keep (do nothing)"
            ),
        )
        on_chat_deleted_all: str = Field(
            default="mark_dangling",
            description=(
                "What to do when ALL chats of a user are deleted. The event carries no chat ids, "
                "so purge deletes every session contributed by this client: "
                "keep | purge (bulk delete is not supported in mark_dangling mode)"
            ),
        )
        reclaim_activation: bool = Field(
            default=False,
            description="When purging, also drop activation rows no other session still references",
        )
        timeout_seconds: float = Field(default=8.0, ge=1.0, le=60.0)

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client

    # ---- transport ----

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
            print(f"[human-kos] chat delete sync failed for {url}: {exc}")
            return None

    # ---- event bus entry point ----

    async def event(
        self,
        event: Optional[Dict[str, Any]] = None,
        __event_name__: Optional[str] = None,
        **_: Any,
    ) -> None:
        """Handle one LoopX-agnostic Open WebUI event payload."""
        payload = event or {}
        name = __event_name__ or str(payload.get("event") or "")
        if name == CHAT_DELETED:
            await self._on_chat_deleted(payload)
        elif name in CHAT_DELETED_ALL_NAMES:
            await self._on_chat_deleted_all()

    async def _on_chat_deleted(self, payload: Dict[str, Any]) -> None:
        policy = str(self.valves.on_chat_deleted or "mark_dangling").strip().lower()
        if policy == "keep":
            return
        chat_id = self._chat_id(payload)
        if not chat_id:
            return
        if policy == "purge":
            await self._request(
                "DELETE",
                "/v1/bridge/sessions/by-external",
                params={
                    "source_client": SOURCE_CLIENT,
                    "external_session_id": chat_id,
                    "reclaim_activation": "true" if self.valves.reclaim_activation else "false",
                },
            )
            return
        await self._request(
            "POST",
            "/v1/bridge/sessions/mark-dangling",
            json={"source_client": SOURCE_CLIENT, "external_session_ids": [chat_id]},
        )

    async def _on_chat_deleted_all(self) -> None:
        policy = str(self.valves.on_chat_deleted_all or "mark_dangling").strip().lower()
        if policy != "purge":
            # The event carries only the user id, so there is nothing to mark precisely.
            return
        # An empty known-id set turns a reconcile pass into "purge every session this
        # client contributed", which is exactly what deleting all chats means.
        await self._request(
            "POST",
            "/v1/bridge/sessions/reconcile",
            json={
                "source_client": SOURCE_CLIENT,
                "known_external_ids": [],
                "mark_dangling": True,
                "commit": True,
                "reclaim_activation": bool(self.valves.reclaim_activation),
            },
        )

    @staticmethod
    def _chat_id(payload: Dict[str, Any]) -> str:
        subject = payload.get("subject") or {}
        if isinstance(subject, dict) and subject.get("id") and subject.get("type") in (None, "chat"):
            return str(subject["id"])
        return ""


def event_handler() -> List[Callable[..., Awaitable[None]]]:
    """Expose the bound handler for adapters that wire events without the class loader."""
    return [Event().event]
