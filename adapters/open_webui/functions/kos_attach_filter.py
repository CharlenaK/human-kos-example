"""
title: Human KOS Five-Facet /attach Filter
author: Human KOS Phase 3 Reference Adapter
version: 0.1.0
license: MIT
description: Zero-fork Open WebUI v0.13.5 Filter Function that intercepts /attach commands, queries standalone kos-engine for strictly isolated 5-facet candidates, and writes confirmed anchors to DB III (personal_bridge.sqlite).
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field

_ATTACH_CONFIRM_RE = re.compile(r"^/attach\s+confirm\s+(.+)$", re.IGNORECASE | re.DOTALL)
_ATTACH_GC_RE = re.compile(r"^/attach\s+gc(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_ATTACH_PROPOSE_RE = re.compile(r"^/attach(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_FACET_ORDER = ("DOMAIN", "ACTIVITY", "PROCESS", "ARTIFACT", "STANCE")

# Open WebUI keeps incognito chats out of the chat list: v0.13.5 uses `temporary:` and
# older versions used `local:`. A /attach done in such a chat therefore writes a DB III
# row that `Chats.get_chat_list_by_user_id()` can never return, so the `/attach gc scan`
# diff must not read it as "the source chat was deleted" (BUG-10).
_UNLISTED_CHAT_ID_PREFIXES = ("temporary:", "local:")

# Appended to every system message on the deterministic /attach gc paths. A Filter's
# inlet runs BEFORE the model, so any tool result the model can fetch already reflects
# the finished operation; without this note models read "stats unchanged" as "nothing
# happened" and contradict the visible plugin output (observed in live testing).
_GC_AUTHORITY_NOTE = (
    "该动作已由插件在本次模型调用之前执行完毕（Filter 的 inlet 先于模型运行）。"
    "你现在能查到的任何统计或清单都已经是执行后的状态，因此不要调用工具去“核对”，"
    "不要否认、质疑或改写该结果；请只用一句话向用户确认，不要复述数字。"
)


# The plugin output of the current `/attach gc` turn, keyed by chat id. `inlet` runs
# before the model and `outlet` after it; this is how the outlet knows what the plugin
# already told the user, so it can make the assistant bubble deterministic.
_GC_PENDING: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_GC_PENDING_TTL_SECONDS = 15 * 60
_GC_PENDING_MAX = 32

# Appended to the deterministic assistant bubble on `/attach gc` turns.
_GC_OVERRIDE_SUFFIX = (
    "（本回合的命令由 Human KOS 插件在生成之前确定性执行，模型未参与判定，"
    "以上插件输出即为本次操作的唯一结论。）"
)


def _remember_gc_text(chat_id: str, text: str) -> None:
    now = time.time()
    _GC_PENDING[chat_id] = (now, text)
    while len(_GC_PENDING) > _GC_PENDING_MAX:
        _GC_PENDING.popitem(last=False)


def _take_gc_text(chat_id: str) -> Optional[str]:
    item = _GC_PENDING.pop(chat_id, None)
    if not item:
        return None
    recorded_at, text = item
    if time.time() - recorded_at > _GC_PENDING_TTL_SECONDS:
        return None
    return text


def _strip_model_tools(body: Dict[str, Any]) -> None:
    """Remove every tool surface from one request so the model cannot self-verify.

    `/attach gc` runs entirely inside `inlet`, before the model. Live testing showed
    the model then calling `kos_get_meta`, reading the *post-operation* stats and
    announcing "nothing was deleted" — contradicting the plugin. A system-message
    hint did not stop it. A deterministic command needs no tools, so the turn runs
    tool-free.

    `/attach confirm` gets the same treatment for the same reason: the write already
    happened in `inlet`. Left with tools, the model called the DB III write tool with
    the same anchors and persisted a second session behind the user's back. The engine
    no longer exposes that tool, and this strip keeps the confirm turn from growing a
    model-driven write path in any future client build.
    """
    for key in ("tool_ids", "tools", "tool_servers"):
        if key in body:
            body[key] = [] if isinstance(body[key], list) else None


def _extract_last_user_text(messages: List[Dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return "\n".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ).strip()
    return ""


def _parse_confirm_bindings(spec: str) -> List[Dict[str, Any]]:
    """Parse `FACET:node_id` pairs separated by commas or whitespace."""
    bindings: List[Dict[str, Any]] = []
    for token in re.split(r"[\s,，;；]+", spec.strip()):
        if not token or ":" not in token:
            continue
        facet, node_id = token.split(":", 1)
        facet_up = facet.strip().upper()
        node_id = node_id.strip()
        if facet_up in _FACET_ORDER and node_id:
            bindings.append(
                {
                    "facet_type": facet_up,
                    "node_id": node_id,
                    "pack_id": "core",
                    "confidence": 0.95,
                    "binding_source": "user_attach",
                }
            )
    return bindings


def _format_proposal_context(proposal: Dict[str, Any], map_url: str) -> str:
    by_facet = proposal.get("candidates_by_facet", {})
    boundary = proposal.get("license_boundary", {})
    lines = [
        "[Human KOS /attach 五维正交分面隔离候选（来自独立只读 L1 + kos-engine）]",
        "规则：以下五个分面物理隔离，不应跨分面混排；请向用户分面呈现候选，由用户确认后使用 `/attach confirm FACET:node_id ...` 写回 DB III。",
        f"2D 知识世界地图：{map_url}",
        "",
    ]
    for facet in _FACET_ORDER:
        cands = by_facet.get(facet, [])
        lines.append(f"### {facet} ({len(cands)})")
        if not cands:
            lines.append("- （无匹配候选）")
        for c in cands[:5]:
            lbl = c.get("canonical_label_zh") or c.get("canonical_label_en") or c.get("node_id")
            lines.append(
                f"- `{facet}:{c['node_id']}` **{lbl}** — {c.get('breadcrumb_path', '')} "
                f"(IC={c.get('info_content', 0):.2f}, {c.get('license_spdx', '')})"
            )
    if boundary.get("share_alike_triggered"):
        lines.append(f"\n> ShareAlike 合规提示：{boundary.get('summary', '')}")
    return "\n".join(lines)


class Filter:
    class Valves(BaseModel):
        kos_api_url: str = Field(
            default="http://127.0.0.1:8787",
            description=(
                "kos-engine HTTP API base URL, as seen FROM Open WebUI's own process. "
                "Docker Desktop: use http://host.docker.internal:8787"
            ),
        )
        public_map_base: str = Field(
            default="",
            description=(
                "Base URL used when writing the /map link into the chat, as seen FROM YOUR BROWSER. "
                "Leave empty to reuse kos_api_url; set http://127.0.0.1:8787 when Open WebUI runs in Docker"
            ),
        )
        retrieval_mode: str = Field(
            default="hybrid",
            description="Retrieval mode: hybrid | bm25 | vector",
        )
        top_k_per_facet: int = Field(
            default=5,
            ge=1,
            le=20,
            description="Maximum isolated candidates returned per facet",
        )
        timeout_seconds: float = Field(
            default=10.0,
            ge=1.0,
            le=60.0,
            description="HTTP request timeout to kos-engine",
        )
        auto_premount: bool = Field(
            default=False,
            description="Optional silent read-only 5-facet grounding without /attach prefix",
        )
        unlisted_session_ttl_days: int = Field(
            default=30,
            ge=0,
            le=3650,
            description=(
                "Days a temporary:/local: chat may stay in DB III before `/attach gc scan` marks it "
                "for review. The pass only marks; `/attach gc confirm` still owns the delete. "
                "0 disables the TTL pass"
            ),
        )

    class UserValves(BaseModel):
        enabled: bool = Field(default=True, description="Enable /attach filter for this user")

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client

    async def _emit_status(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        description: str,
        done: bool = True,
    ) -> None:
        if emitter is not None:
            await emitter({"type": "status", "data": {"description": description, "done": done}})

    async def _emit_message(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        content: str,
    ) -> None:
        """Append content the operator must see regardless of what the model chooses to say.

        A system message alone is invisible in the chat transcript, so a model that
        ignores it would hide a pending-deletion list. Same pattern as the Explore
        Action card (D-10).
        """
        if emitter is not None:
            await emitter({"type": "message", "data": {"content": "\n\n" + content}})

    async def _request_json(self, method: str, path: str, **kwargs: Any) -> Any:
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
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"kos-engine 返回错误 {exc.response.status_code}（{url}）：{exc.response.text[:200]}"
            ) from exc
        except httpx.TransportError as exc:
            raise RuntimeError(
                f"无法连接 kos-engine：{url}。请确认 kos-engine 已启动；"
                "如果 Open WebUI 运行在 Docker 里，请把 Valves 的 kos_api_url 改成 "
                "http://host.docker.internal:8787"
            ) from exc

    async def _post_json(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self._request_json("POST", path, json=payload)

    async def _handle_gc(
        self,
        args: str,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        messages: List[Dict[str, Any]],
        chat_id: str = "",
        user: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Deterministic dangling-session review, scan and cleanup.

        Nothing is deleted on the listing pass: the operator sees exactly which
        DB III sessions lost their source conversation and confirms explicitly.
        `scan` covers the events that never arrived (kos-engine down at delete
        time): it diffs DB III against the user's live chat ids and only *marks*.
        """

        async def publish(text: str) -> None:
            if chat_id:
                _remember_gc_text(chat_id, text)
            await self._emit_message(emitter, text)

        tokens = [tok for tok in re.split(r"[\s,，;；]+", (args or "").strip()) if tok]
        action = tokens[0].lower() if tokens else ""
        if action in {"scan", "rescan", "扫描", "对账"}:
            await self._handle_gc_scan(user, emitter, messages, publish)
            return

        confirming = action in {"confirm", "确认", "--confirm"}
        if not confirming:
            rows = await self._request_json(
                "GET",
                "/v1/bridge/sessions/dangling",
                params={"source_client": "open_webui", "limit": 100},
            )
            if not rows:
                empty_note = (
                    "DB III 当前没有待清理记录：本 Client 未报告任何已删除会话，也没有超过 TTL 的临时会话。"
                    "若刚刚删过会话，请确认 Event 函数 `Chat Delete Sync` 已启用。"
                )
                messages.insert(0, {"role": "system", "content": f"[Human KOS /attach gc] {empty_note}"})
                await publish(f"**Human KOS 插件输出（非模型生成）**\n\n{empty_note}")
                await self._emit_status(emitter, "DB III 无待清理记录", done=True)
                return
            lines = ["[Human KOS /attach gc 待清理清单（源会话已删除，或临时会话已超过 TTL）]", ""]
            for row in rows[:30]:
                lines.append(
                    f"- `{row.get('session_uid')}` {row.get('title', '')}"
                    f"（{len(row.get('mappings') or [])} 个锚点，标记于 {row.get('dangling_at') or '未知'}）"
                )
            lines.extend(
                [
                    "",
                    "确认清理请输入 `/attach gc confirm all`（全部），或 `/attach gc confirm <session_uid> ...`（逐条）。",
                    "在确认之前不会删除任何数据。",
                ]
            )
            checklist = "\n".join(lines)
            messages.insert(
                0,
                {
                    "role": "system",
                    "content": (
                        "[Human KOS /attach gc] 以下清单由插件直接生成并已执行完毕；"
                        "模型不应否认、不应重复调用工具，请只用一句话确认给用户。\n\n" + checklist
                    ),
                },
            )
            # Always visible in the transcript, even when the model ignores the system message.
            await publish("**Human KOS 插件输出（非模型生成）**\n\n" + checklist)
            await self._emit_status(emitter, f"发现 {len(rows)} 条待清理会话（未删除）", done=True)
            return

        targets = tokens[1:]
        if not targets:
            note = "未指定要清理的 session_uid，本次没有删除任何数据。请使用 `/attach gc confirm all` 或 `/attach gc confirm <session_uid>`。"
            messages.insert(0, {"role": "system", "content": f"[Human KOS /attach gc] {note}"})
            await publish(f"**Human KOS 插件输出（非模型生成）**\n\n{note}")
            await self._emit_status(emitter, "请指定要清理的 session_uid，或使用 `all`", done=True)
            return

        if len(targets) == 1 and targets[0].lower() in {"all", "全部"}:
            result = await self._post_json(
                "/v1/bridge/sessions/purge",
                {"source_client": "open_webui", "reclaim_activation": True},
            )
            messages.insert(
                0,
                {
                    "role": "system",
                    "content": (
                        f"[Human KOS /attach gc] 已清理 {result.get('purged', 0)} 条 dangling 会话，"
                        f"回收 {result.get('mappings_removed', 0)} 条锚点。\n\n" + _GC_AUTHORITY_NOTE
                    ),
                },
            )
            await publish(
                "**Human KOS 插件输出（非模型生成）**\n\n"
                f"**已清理 {result.get('purged', 0)} 条 dangling 会话**，回收 "
                f"{result.get('mappings_removed', 0)} 条锚点、{result.get('activation_reclaimed', 0)} 个独占激活。"
            )
            await self._emit_status(emitter, f"已清理 {result.get('purged', 0)} 条待清理会话", done=True)
            return

        removed = 0
        mappings_removed = 0
        for uid in targets:
            if not re.fullmatch(r"sess_[A-Za-z0-9]+", uid):
                continue
            res = await self._request_json(
                "DELETE",
                f"/v1/bridge/sessions/{uid}",
                params={"reclaim_activation": "true"},
            )
            removed += 1 if res.get("deleted") else 0
            mappings_removed += int(res.get("mappings_removed") or 0)
        messages.insert(
            0,
            {
                "role": "system",
                "content": (
                    f"[Human KOS /attach gc] 已删除 {removed} 条会话，回收 {mappings_removed} 条锚点。\n\n"
                    + _GC_AUTHORITY_NOTE
                ),
            },
        )
        await publish(
            "**Human KOS 插件输出（非模型生成）**\n\n"
            f"**已删除 {removed} 条会话**，回收 {mappings_removed} 条锚点。"
        )
        await self._emit_status(emitter, f"已删除 {removed} 条会话", done=True)

    async def _handle_gc_scan(
        self,
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        messages: List[Dict[str, Any]],
        publish: Callable[[str], Awaitable[None]],
    ) -> None:
        """Mark DB III rows whose chat is gone but whose event never arrived.

        `chat.deleted` is fire-and-forget and swallowed on error, so a chat deleted
        while kos-engine is down leaves a session that never becomes dangling and
        therefore never shows up in `/attach gc`. This pass diffs DB III against
        the user's live chat ids and only *marks* — deleting stays behind the
        existing `confirm` step.

        Incognito chats are spared by that diff (BUG-10) and would therefore never be
        reclaimable, so the same scan ages them out by TTL (IMPR-14): expired ones are
        marked, which feeds the very same review-and-confirm path.
        """
        known = await self._known_chat_ids(user)
        if known is None:
            note = (
                "无法读取本用户的 Open WebUI 会话列表，因此不能判断哪些会话已经消失；"
                "本次没有修改任何记录。`/attach gc` 仍可列出已被事件标记的条目；"
                "如需手工对账，可调用 `POST /v1/bridge/sessions/reconcile`。"
            )
            messages.insert(0, {"role": "system", "content": f"[Human KOS /attach gc scan] {note}"})
            await publish(f"**Human KOS 插件输出（非模型生成）**\n\n{note}")
            await self._emit_status(emitter, "无法读取会话列表，未做标记", done=True)
            return

        # Incognito chats are alive but unlistable, so they join the "still here" side of
        # the diff instead of being condemned by it (BUG-10).
        unlisted = await self._unlisted_session_ids()
        result = await self._post_json(
            "/v1/bridge/sessions/reconcile",
            {
                "source_client": "open_webui",
                "known_external_ids": sorted(known | unlisted),
                "mark_dangling": True,
                "commit": False,
            },
        )
        scanned = int(result.get("scanned") or 0)
        marked = int(result.get("newly_marked") or 0)
        orphans = list(result.get("orphans") or [])

        # The same scan ages out the rows it deliberately spared (IMPR-14). Marking
        # only: `/attach gc` lists them and `confirm` is still the delete step.
        ttl = await self._expire_unlisted_sessions()
        expired = [str(uid) for uid in (ttl.get("expired") or [])]
        renewed = [str(uid) for uid in (ttl.get("renewed") or [])]

        lines = [
            "[Human KOS /attach gc scan 对账结果]",
            f"- DB III 中本 Client 会话：{scanned} 条",
            f"- Open WebUI 现存会话：{len(known)} 条",
            f"- 本次新增标记：{marked} 条",
        ]
        if unlisted:
            lines.append(
                f"- 另有 {len(unlisted)} 条临时会话（以 temporary: / local: 开头）未列入会话清单，"
                "未超期前按存活处理、不参与判删"
            )
        if ttl.get("enabled") and ttl.get("error"):
            lines.append(f"- 临时会话 TTL：检查失败（{ttl['error']}），本次没有标记任何记录")
        elif ttl.get("enabled"):
            ttl_line = (
                f"- 临时会话 TTL：超过 {int(ttl.get('ttl_days') or 0)} 天未使用的临时会话，"
                f"本次新增标记 {len(expired)} 条"
            )
            if renewed:
                ttl_line += f"；另有 {len(renewed)} 条在标记后又有 `/attach`，已撤回标记"
            lines.append(ttl_line)
        else:
            lines.append("- 临时会话 TTL：已在 Valve `unlisted_session_ttl_days` 中关闭（0 = 永不回收）")
        if orphans:
            lines.append("")
            lines.append("已标记为「源会话已删除」（未删除，需人工确认）：")
            for uid in orphans[:10]:
                lines.append(f"- `{uid}`")
            if len(orphans) > 10:
                lines.append(f"- …另有 {len(orphans) - 10} 条")
        if expired:
            lines.append("")
            lines.append("以下临时会话超过 TTL，同样只标记、未删除：")
            for uid in expired[:10]:
                lines.append(f"- `{uid}`")
            if len(expired) > 10:
                lines.append(f"- …另有 {len(expired) - 10} 条")
        if orphans or expired:
            lines.append("")
            lines.append("现在可以输入 `/attach gc` 查看清单，再用 `/attach gc confirm …` 清理。")
        else:
            lines.append("")
            lines.append("DB III 与 Open WebUI 会话列表一致，没有漏标或超期记录。")
        report = "\n".join(lines)

        messages.insert(
            0,
            {
                "role": "system",
                "content": (
                    "[Human KOS /attach gc] 对账由插件直接完成（只标记、不删除）。\n\n"
                    + report
                    + "\n\n"
                    + _GC_AUTHORITY_NOTE
                ),
            },
        )
        await publish("**Human KOS 插件输出（非模型生成）**\n\n" + report)
        status = f"对账完成：新增标记 {marked} 条"
        if expired:
            status += f"，另有 {len(expired)} 条临时会话超期"
        await self._emit_status(emitter, status, done=True)

    async def _known_chat_ids(
        self, user: Optional[Dict[str, Any]]
    ) -> Optional[set]:
        """Every chat id owned by the user, or None when the host APIs are unavailable.

        Runs inside Open WebUI, so the ORM is imported directly instead of calling
        back over HTTP (no token, no loopback, no extra port). Archived chats count
        as alive: archiving does not delete the record. Returning None rather than
        an empty set keeps a read failure from being mistaken for "all deleted".
        """
        if not isinstance(user, dict) or not user.get("id"):
            return None
        try:
            from open_webui.models.chats import Chats  # type: ignore[import-not-found]
        except Exception:
            return None

        ids: set = set()
        page = 100
        skip = 0
        try:
            while skip < 20000:
                rows = await Chats.get_chat_list_by_user_id(
                    user["id"], include_archived=True, skip=skip, limit=page
                )
                for row in rows:
                    chat_id = str(getattr(row, "id", "") or "")
                    if chat_id:
                        ids.add(chat_id)
                if len(rows) < page:
                    break
                skip += page
        except Exception:
            return None
        return ids

    async def _unlisted_session_ids(self) -> set:
        """DB III ids whose chat the host can never list, so the diff must treat them as live.

        Reading DB III is a different question from reading the chat list: an incognito
        chat is alive but unlistable, and diffing on the list alone would mark every
        `/attach` performed in one as a lost session (BUG-10). A DB III read failure
        returns an empty set, i.e. the scan keeps its previous behaviour rather than
        vouching for rows it could not check.

        Marked rows stay on the live side too. The TTL pass (IMPR-14) is a second,
        independent rule; letting the diff condemn a TTL-marked row would relabel it as
        "the source chat was deleted" and would also re-mark it right after the TTL pass
        withdrew a stale mark (a chat that was used again is alive by definition).
        """
        try:
            rows = await self._request_json(
                "GET",
                "/v1/bridge/sessions",
                # The engine caps this list at 500 per call (Query(..., le=500)).
                params={"source_client": "open_webui", "limit": 500},
            )
        except Exception:
            return set()
        if not isinstance(rows, list):
            return set()
        unlisted = set()
        for row in rows:
            external = str((row or {}).get("external_session_id") or "")
            if external.startswith(_UNLISTED_CHAT_ID_PREFIXES):
                unlisted.add(external)
        return unlisted

    async def _expire_unlisted_sessions(self) -> Dict[str, Any]:
        """Apply the TTL of the sessions the diff has to spare; never delete them.

        These rows are spared by the scan diff on purpose, so without a TTL of their own
        nothing could ever reclaim them (BUG-10's known cost, withdrawn by IMPR-14).
        A failure or a disabled TTL keeps the rest of the scan intact: the caller only
        loses one report line.
        """
        ttl = int(getattr(self.valves, "unlisted_session_ttl_days", 0) or 0)
        if ttl <= 0:
            return {"enabled": False, "ttl_days": 0, "marked": 0, "cleared": 0, "expired": [], "renewed": []}
        try:
            result = await self._post_json(
                "/v1/bridge/sessions/expire-unlisted",
                {
                    "source_client": "open_webui",
                    "ttl_days": float(ttl),
                    "external_id_prefixes": list(_UNLISTED_CHAT_ID_PREFIXES),
                },
            )
        except Exception as exc:
            return {
                "enabled": True,
                "ttl_days": ttl,
                "error": str(exc)[:160],
                "marked": 0,
                "cleared": 0,
                "expired": [],
                "renewed": [],
            }
        if not isinstance(result, dict):
            return {
                "enabled": True,
                "ttl_days": ttl,
                "error": "返回格式不可识别",
                "marked": 0,
                "cleared": 0,
                "expired": [],
                "renewed": [],
            }
        return {"enabled": True, "ttl_days": ttl, **result}

    async def inlet(
        self,
        body: Dict[str, Any],
        __user__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return body

        user_text = _extract_last_user_text(messages)
        if not user_text:
            return body

        m_confirm = _ATTACH_CONFIRM_RE.match(user_text)
        if m_confirm:
            bindings = _parse_confirm_bindings(m_confirm.group(1))
            if not bindings:
                await self._emit_status(__event_emitter__, "未解析到有效的 FACET:node_id 绑定项", done=True)
                return body
            chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "owui-session")
            title = str(body.get("metadata", {}).get("title") or "").strip()
            if not title or title.lower().startswith("/attach"):
                # The chat title is often still unset when the confirm command is the
                # first message, so fall back to the first real question instead of
                # storing the raw command as the DB III title.
                title = next(
                    (
                        str(m.get("content", "")).strip()[:60]
                        for m in messages
                        if m.get("role") == "user"
                        and isinstance(m.get("content"), str)
                        and not str(m.get("content", "")).lstrip().lower().startswith("/attach")
                    ),
                    "未命名挂载会话",
                )
            transcript = "\n".join(
                f"[{m.get('role', 'user')}] {m.get('content', '')}"
                for m in messages
                if isinstance(m.get("content"), str)
            )
            await self._emit_status(__event_emitter__, "正在校验 L1 节点并写入 DB III…", done=False)
            result = await self._post_json(
                "/v1/bridge/attach/confirm",
                {
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": title,
                        "content_text": transcript,
                        "turn_count": len(messages),
                    },
                    "bindings": bindings,
                },
            )
            applied = result.get("applied_bindings", [])
            summary_note = (
                f"[Human KOS DB III 挂载成功] session_uid={result['session']['session_uid']}, "
                f"已绑定 {len(applied)} 个五维锚点："
                + ", ".join(f"{b['facet_type']}:{b['node_id']}({b['canonical_label']})" for b in applied)
            )
            messages.insert(0, {"role": "system", "content": summary_note})
            await self._emit_status(__event_emitter__, f"已挂载 {len(applied)} 个五维锚点至 DB III", done=True)
            # The mount is already persisted; the model has nothing left to do here and
            # must not be able to reach a DB III write while it explains the result.
            _strip_model_tools(body)
            return body

        m_gc = _ATTACH_GC_RE.match(user_text)
        if m_gc:
            chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "")
            await self._handle_gc(m_gc.group(1) or "", __event_emitter__, messages, chat_id, __user__)
            # Deterministic turn: no tools, so the model cannot "verify" the result
            # against post-operation counters and contradict the plugin.
            _strip_model_tools(body)
            return body

        m_propose = _ATTACH_PROPOSE_RE.match(user_text)
        if m_propose or self.valves.auto_premount:
            query_text = (m_propose.group(1) or "").strip() if m_propose else user_text
            if not query_text:
                # Fall back to prior conversation text when user simply types `/attach`
                query_text = " ".join(
                    str(m.get("content", ""))
                    for m in messages[-6:]
                    if isinstance(m.get("content"), str) and not str(m.get("content", "")).startswith("/attach")
                ).strip()
            if not query_text:
                return body

            await self._emit_status(__event_emitter__, "正在检索 Human KOS 五维正交分面候选…", done=False)
            proposal = await self._post_json(
                "/v1/bridge/attach/propose",
                {
                    "query_text": query_text,
                    "mode": self.valves.retrieval_mode,
                    "top_k_per_facet": self.valves.top_k_per_facet,
                },
            )
            map_url = f"{(self.valves.public_map_base or self.valves.kos_api_url).rstrip('/')}/map"
            context_block = _format_proposal_context(proposal, map_url)
            messages.insert(0, {"role": "system", "content": context_block})
            await self._emit_status(__event_emitter__, "已注入五维隔离候选池（等待人工确认挂载）", done=True)

        return body

    async def outlet(
        self,
        body: Dict[str, Any],
        __user__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """Make the assistant bubble deterministic on `/attach gc` turns.

        The command is executed by this filter in `inlet`, before the model runs.
        Live testing with a real model showed that no prompt hint makes it accept a
        side effect it did not perform: it re-reads `bridge_stats` (already
        post-operation), calls it "unchanged", and announces that nothing was
        deleted. The model's prose is therefore discarded for this turn and the
        bubble is rebuilt from the plugin's own output. Open WebUI persists outlet
        changes and pushes them to the client as a `chat:outlet` event.
        """
        messages = body.get("messages")
        chat_id = str(body.get("chat_id") or "")
        if not chat_id or not isinstance(messages, list) or not messages:
            return body

        plugin_text = _take_gc_text(chat_id)
        if not plugin_text:
            return body

        text = f"{plugin_text}\n\n{_GC_OVERRIDE_SUFFIX}"
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                msg["content"] = text
                msg.pop("tool_calls", None)
                # 0.13.x renders the structured `output` parts, not `content`; leaving the
                # model's parts in place would keep the contradiction on screen even
                # though the stored `content` is deterministic.
                if isinstance(msg.get("output"), list) and msg["output"]:
                    tail = msg["output"][-1]
                    msg["output"] = [
                        {
                            "type": "message",
                            "id": (tail.get("id") if isinstance(tail, dict) else None) or "msg_kos_gc",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ]
                break
        return body
