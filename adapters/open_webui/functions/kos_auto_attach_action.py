"""
title: Human KOS Auto-Attach Action
author: Human KOS Phase 3 Reference Adapter
version: 0.6.0
license: MIT
description: Zero-fork Open WebUI v0.14.3 Action Function that runs session-unrelated autonomous 5-facet retrieval (hybrid + taxonomy tree drill-down) via kos-engine and commits verified anchors to DB III with zero extra chat bubbles and a compact StatusHistory UI that replaces its own previous trail on re-run. Every auto-attach run replaces the session's complete previous anchor set (auto and manual); clicking on a newly regenerated sibling or an edited user-message branch resets the session mount first. Tags are projected from the full DB III mapping set; every DB III session records its regeneration_index and assistant_message_id.
"""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field

_KOS_CMD_PREFIX_RE = re.compile(r"^/attach(?:-manual)?(?:\s|$)", re.IGNORECASE)
_UNLISTED_CHAT_ID_PREFIXES = ("temporary:", "local:")

# DB III session metadata: the assistant message that produced the current mount.
# Open WebUI has no request-level "edit and send" flag, so the adapter resolves the
# host chat tree and compares this anchor with the clicked reply's ancestry. A regenerated
# sibling or an edited user-message branch no longer contains the anchor -> reset the mount.
_ASSISTANT_MESSAGE_ID_KEY = "assistant_message_id"

# Every status this Action emits carries this flag, so the next run on the same message
# can clear the previous trail instead of stacking a second copy of it below the first.
# Open WebUI appends every `status` event to the message `statusHistory` and never
# replaces one, so the replacement has to be done by the adapter itself.
_KOS_STATUS_FLAG = "kos_auto_attach"
# Entries written before the flag existed are still recognised, otherwise the trails
# already accumulated in existing chats would survive the first run after the upgrade.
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

# One-way projection from KOS 5 facets to Open WebUI native resource_tag names & palette.
# Palette values come strictly from Open WebUI src/lib/utils/tags.ts::tagColors.
_FACET_TAG_META: Dict[str, Tuple[str, str]] = {
    "DOMAIN": ("域·", "blue"),
    "ACTIVITY": ("活·", "green"),
    "PROCESS": ("法·", "teal"),
    "ARTIFACT": ("物·", "amber"),
    "STANCE": ("姿·", "violet"),
}
_KOS_TAG_PREFIXES: Tuple[str, ...] = tuple(prefix for prefix, _ in _FACET_TAG_META.values())
_ATTACHED_TITLE_BADGE = "✦ "


def _canonical_title(title: Any) -> str:
    """Strip the optional Open WebUI attached badge; DB III stores the clean title."""
    value = str(title or "").strip()
    while value.startswith(_ATTACHED_TITLE_BADGE):
        value = value[len(_ATTACHED_TITLE_BADGE):].lstrip()
    if value == _ATTACHED_TITLE_BADGE.strip():
        value = ""
    return value


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


def _clean_conversation_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filter out historical /attach* command turns so KOS metadata never loops back into retrieval."""
    cleaned: List[Dict[str, Any]] = []
    skip_next_assistant = False
    for msg in messages:
        role = str(msg.get("role") or "")
        text = _content_to_text(msg.get("content"))
        if role == "user" and _KOS_CMD_PREFIX_RE.match(text):
            skip_next_assistant = True
            continue
        if skip_next_assistant and role == "assistant":
            skip_next_assistant = False
            continue
        skip_next_assistant = False
        if role in ("user", "assistant") and text:
            cleaned.append({"role": role, "content": text})
    return cleaned


def _build_session_and_query(
    body: Dict[str, Any],
    messages: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    cleaned = _clean_conversation_messages(messages)
    chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "owui-session")
    title = _canonical_title(body.get("metadata", {}).get("title") or "")
    if not title or _KOS_CMD_PREFIX_RE.match(title):
        title = next(
            (_canonical_title(m["content"])[:60] for m in cleaned if m["role"] == "user" and m["content"]),
            "未命名挂载会话",
        )
    transcript = "\n".join(f"[{m['role']}] {m['content']}" for m in cleaned)
    # Focus on recent turns for retrieval pre-warm while keeping full transcript for DB III fingerprinting.
    recent = cleaned[-8:]
    query_text = "\n".join(f"[{m['role']}] {m['content'][:700]}" for m in recent).strip()
    session_payload = {
        "source_client": "open_webui",
        "external_session_id": chat_id,
        "title": title,
        "content_text": transcript or query_text,
        "turn_count": len(cleaned) or 1,
    }
    return session_payload, query_text


async def _host_chat_title(chat_id: str) -> Optional[str]:
    """Read the authoritative Open WebUI chat title, or return None when unavailable.

    `body["metadata"]["title"]` is routinely absent in Action/Filter payloads, so DB III used
    to store the first user message truncated to 60 chars as the session title — a truncated
    prompt, not the conversation's title. The host's own `Chats` table is the only
    authoritative source; temporary/incognito chats never have one, and every failure mode
    falls back to the existing heuristic instead of breaking the mount.
    """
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


async def _apply_host_chat_title(session_payload: Dict[str, Any], chat_id: str) -> None:
    """Override the payload title with the host chat title when one exists."""
    title = await _host_chat_title(chat_id)
    if title and not _KOS_CMD_PREFIX_RE.match(title):
        session_payload["title"] = title


def _is_previous_kos_status(entry: Any) -> bool:
    """True for a status entry this Action wrote on an earlier run (flagged or legacy)."""
    if not isinstance(entry, dict):
        return False
    if entry.get(_KOS_STATUS_FLAG) is True:
        return True
    description = entry.get("description")
    if not isinstance(description, str):
        return False
    return any(
        description.startswith(prefix) for prefix in _LEGACY_KOS_STATUS_PREFIXES
    ) or bool(_KOS_LEGACY_STATUS_RE.match(description))


async def _clear_previous_kos_status(chat_id: str, message_id: str) -> int:
    """Drop the status trail of previous runs from this message; return how many entries went.

    Open WebUI only ever appends `status` events to `statusHistory`, so a re-run used to
    leave the whole previous trail above the new one. Cleaning the row here keeps a single
    trail on disk (the open tab is re-synced from this row by `_status_history_sync`),
    and the whole thing degrades to a no-op when the host tables are unreachable.
    """
    if not chat_id or not message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return 0
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
        if not isinstance(message, dict):
            return 0
        history = message.get("statusHistory")
        if not isinstance(history, list) or not history:
            return 0
        kept = [entry for entry in history if not _is_previous_kos_status(entry)]
        removed = len(history) - len(kept)
        if removed <= 0:
            return 0
        await Chats.upsert_message_to_chat_by_id_and_message_id(
            chat_id, message_id, {"statusHistory": kept}
        )
        return removed
    except Exception:
        return 0


async def _status_history_sync(
    chat_id: str, message_id: str, body: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Action-result `messages` payload that replaces the tab local status trail with the stored one.

    The host merges `messages[]` from an action response into its in-memory history before it
    saves the chat, so a stale local copy cannot write the cleared entries back to the database.
    """
    if not chat_id or not message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return {}
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
    except Exception:
        return {}
    if not isinstance(message, dict):
        return {}
    history = message.get("statusHistory")
    if not isinstance(history, list):
        history = []
    entry: Dict[str, Any] = {"id": message_id, "statusHistory": history}
    # Echo the text the tab already has: the host merge marks a message as edited whenever
    # the incoming entry carries no `content`, so a status-only update would stash the old
    # text in `originalContent` on every run.
    for item in (body or {}).get("messages") or []:
        if isinstance(item, dict) and item.get("id") == message_id and isinstance(item.get("content"), str):
            entry["content"] = item["content"]
            break
    return {"messages": [entry]}


def _as_generation(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed >= 1 else None
    return None


def _should_reset_session(
    existing: Optional[Dict[str, Any]],
    generation: Optional[int],
    branch_context: Optional[Dict[str, Any]] = None,
) -> bool:
    """A new reply branch replaces the previous mount instead of accumulating on it.

    `existing.metadata.regeneration_index` identifies which reply produced the current
    record on the same user message. `existing.metadata.assistant_message_id` identifies
    the exact reply; if that reply is no longer an ancestor of the clicked assistant, the
    user message was edited and re-sent (or another sibling branch was chosen) and the
    old mount belongs to an abandoned branch. Records written before the anchor existed
    fall back to: a user message with a sibling is a branch even when its ordinal is 1.
    """
    if not isinstance(existing, dict):
        return False
    current = _as_generation(generation)
    if current is None:
        return False
    metadata = existing.get("metadata")
    meta = metadata if isinstance(metadata, dict) else {}
    stored_anchor = meta.get(_ASSISTANT_MESSAGE_ID_KEY)
    if isinstance(branch_context, dict):
        chain = branch_context.get("chain")
        if (
            isinstance(stored_anchor, str)
            and stored_anchor
            and isinstance(chain, set)
            and stored_anchor not in chain
        ):
            return True
        if (
            not (isinstance(stored_anchor, str) and stored_anchor)
            and branch_context.get("user_has_siblings")
        ):
            return True
    stored = _as_generation(meta.get("regeneration_index"))
    if stored == current:
        return False
    if current > 1:
        return True
    return stored is not None


async def _reply_generation(chat_id: str, message_id: str) -> Optional[int]:
    """Resolve the clicked assistant's 1-based sibling ordinal from the Open WebUI chat tree."""
    if not chat_id or not message_id:
        return None
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
        if not isinstance(message, dict):
            return None
        parent_id = message.get("parentId")
        if not isinstance(parent_id, str) or not parent_id:
            return None
        parent = await Chats.get_message_by_id_and_message_id(chat_id, parent_id)
        if not isinstance(parent, dict):
            return None
        children = parent.get("childrenIds")
        if not isinstance(children, list) or message_id not in children:
            return None
        return children.index(message_id) + 1
    except Exception:
        return None


async def _host_branch_context(chat_id: str, message_id: str) -> Optional[Dict[str, Any]]:
    """Resolve the clicked reply's ancestry in the Open WebUI chat tree.

    Open WebUI's two ways of producing another LLM reply are structurally different:

    * Regenerate keeps the same user message and appends an assistant sibling.
    * Edit + Send creates a **new user message** under the edited message's parent and
      keeps the old user message and its whole branch as siblings.

    The host exposes neither operation as a request flag, so the Action inspects the
    tree once. `chain` is the set of message ids from the clicked assistant up to its
    root; a stored mount anchor outside that set belongs to another branch. The second
    flag covers records written before the anchor was stored: a user message with a
    sibling is the edit-send shape even when its reply ordinal is still 1.
    """
    if not chat_id or not message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return None
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        messages = await Chats.get_messages_map_by_chat_id(chat_id)
    except Exception:
        return None
    if not isinstance(messages, dict) or not messages:
        return None
    current = messages.get(message_id)
    if not isinstance(current, dict) or current.get("role") != "assistant":
        return None
    chain: set[str] = set()
    cursor: Any = message_id
    while isinstance(cursor, str) and cursor and cursor not in chain:
        chain.add(cursor)
        node = messages.get(cursor)
        parent = node.get("parentId") if isinstance(node, dict) else None
        cursor = parent if isinstance(parent, str) and parent else ""
    user_id = current.get("parentId") if isinstance(current.get("parentId"), str) else ""
    user_has_siblings = False
    if user_id:
        user_node = messages.get(user_id)
        if isinstance(user_node, dict):
            user_parent = user_node.get("parentId")
            user_has_siblings = any(
                other_id != user_id
                and isinstance(node, dict)
                and node.get("role") == "user"
                and node.get("parentId") == user_parent
                and not (
                    isinstance(node.get("meta"), dict)
                    and node.get("meta", {}).get("internal") is True
                )
                for other_id, node in messages.items()
            )
    return {"chain": chain, "user_has_siblings": user_has_siblings}


async def _erase_kos_projection(
    chat_id: str,
    user: Optional[Dict[str, Any]],
    emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
) -> Dict[str, Any]:
    """Remove the KOS tags, title badge and every KOS status entry before a fresh attach.

    Unlike `/attach detach` (BUG-18) this reset is immediately followed by a new mount, so
    old status trails are deleted rather than collapsed into a revocation note.
    """
    summary: Dict[str, Any] = {
        "tags_removed": [],
        "tags_kept": [],
        "title_unbadged": False,
        "status_message_ids": [],
        "skipped_reason": None,
    }
    if not chat_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        summary["skipped_reason"] = "unlisted_chat"
        return summary
    try:
        from open_webui.models.chat_messages import ChatMessages  # type: ignore[import-not-found]
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
        from open_webui.models.tags import Tags  # type: ignore[import-not-found]
    except Exception:
        summary["skipped_reason"] = "host_unavailable"
        return summary

    user_id = str(user.get("id") or "").strip() if isinstance(user, dict) else ""

    try:
        existing = await Tags.get_tags_by_resource("chat", chat_id)
    except Exception:
        existing = []
    names = [str(getattr(tag, "name", "") or "").strip() for tag in (existing or [])]
    kos_names = [name for name in names if name and name.startswith(_KOS_TAG_PREFIXES)]
    kept_names = [name for name in names if name and not name.startswith(_KOS_TAG_PREFIXES)]
    if kos_names:
        try:
            if user_id:
                await Tags.set_resource_tags("chat", chat_id, kept_names, user_id)
            else:
                await Chats.update_chat_tags_by_id(chat_id, kept_names)
            summary["tags_removed"] = kos_names
            summary["tags_kept"] = kept_names
            if emitter is not None:
                await emitter({"type": "chat:tags", "data": kept_names})
        except Exception as exc:
            summary["tags_error"] = str(exc)[:160]

    try:
        title = await Chats.get_chat_title_by_id(chat_id)
        badge = _ATTACHED_TITLE_BADGE.strip()
        if isinstance(title, str) and badge and title.startswith(badge):
            new_title = title[len(badge):].strip()
            if new_title:
                updated = await Chats.update_chat_title_by_id(chat_id, new_title)
                if updated is not None:
                    summary["title_unbadged"] = True
                    if emitter is not None:
                        await emitter({"type": "chat:title", "data": new_title})
    except Exception:
        pass

    try:
        messages_map = await ChatMessages.get_messages_map_by_chat_id(chat_id) or {}
    except Exception:
        messages_map = {}
    cleared: List[str] = []
    for message_id, message in messages_map.items():
        if not isinstance(message, dict):
            continue
        history = message.get("statusHistory")
        if not isinstance(history, list) or not history:
            continue
        kept_history = [entry for entry in history if not _is_previous_kos_status(entry)]
        if len(kept_history) == len(history):
            continue
        try:
            await Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id, message_id, {"statusHistory": kept_history}
            )
            cleared.append(message_id)
        except Exception:
            continue
    summary["status_message_ids"] = cleared
    return summary


async def _status_history_sync_many(
    chat_id: str,
    message_ids: List[str],
    body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return current stored status trails for every cleared message so the tab cannot restore them."""
    if not chat_id or not message_ids or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return {}
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
    except Exception:
        return {}
    content_by_id: Dict[str, str] = {}
    for item in (body or {}).get("messages") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("content"), str):
            content_by_id[item["id"]] = item["content"]
    entries: List[Dict[str, Any]] = []
    for message_id in dict.fromkeys(mid for mid in message_ids if isinstance(mid, str) and mid):
        try:
            message = await Chats.get_message_by_id_and_message_id(chat_id, message_id)
        except Exception:
            continue
        if not isinstance(message, dict):
            continue
        history = message.get("statusHistory")
        if not isinstance(history, list):
            history = []
        entry: Dict[str, Any] = {"id": message_id, "statusHistory": history}
        content = message.get("content")
        if not isinstance(content, str):
            content = content_by_id.get(message_id)
        if isinstance(content, str):
            entry["content"] = content
        entries.append(entry)
    return {"messages": entries} if entries else {}


def _extract_assistant_message_from_owui_response(resp: Any) -> Dict[str, Any]:
    """Normalize dict or Starlette JSONResponse returned by open_webui.utils.chat.generate_chat_completion."""
    data = resp
    if not isinstance(data, dict) and hasattr(resp, "body"):
        raw_body = resp.body
        if isinstance(raw_body, (bytes, bytearray)):
            data = json.loads(raw_body.decode("utf-8"))
        elif isinstance(raw_body, str):
            data = json.loads(raw_body)
    if not isinstance(data, dict):
        raise RuntimeError(f"宿主 LLM 返回了无法识别的响应类型：{type(resp).__name__}")
    if "error" in data and data["error"]:
        raise RuntimeError(f"宿主 LLM 返回错误：{data['error']}")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("宿主 LLM 返回了空的 choices")
    msg = choices[0].get("message") or {}
    return {
        "role": str(msg.get("role") or "assistant"),
        "content": msg.get("content") or "",
        **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {}),
    }


def _resolve_target_model_id(
    preferred_valve: str,
    body: Dict[str, Any],
    model: Optional[Dict[str, Any]],
) -> str:
    if preferred_valve.strip():
        return preferred_valve.strip()
    if isinstance(model, dict):
        info = model.get("info") or {}
        base_id = info.get("base_model_id")
        if isinstance(base_id, str) and base_id.strip():
            return base_id.strip()
        mid = model.get("id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return str(body.get("model") or "").strip()


async def _call_open_webui_host_llm(
    request: Any,
    user: Optional[Dict[str, Any]],
    model_id: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Run one session-unrelated non-streaming completion through Open WebUI's own configured provider."""
    if request is None:
        raise RuntimeError("当前环境缺少 Open WebUI __request__ 上下文，无法调用宿主模型。")
    from open_webui.models.users import UserModel, Users  # type: ignore[import-not-found]
    from open_webui.utils.chat import generate_chat_completion  # type: ignore[import-not-found]

    user_obj = None
    if isinstance(user, dict) and user.get("id"):
        user_obj = await Users.get_user_by_id(user["id"])
    if user_obj is None and isinstance(user, dict):
        user_obj = UserModel(**user)
    if user_obj is None:
        raise RuntimeError("无法解析 Open WebUI 用户对象，无法调用宿主模型。")

    form_data = {
        "model": model_id,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.1,
        "stream": False,
        "metadata": {"task": "kos_auto_attach"},
    }

    # Preserve outer request.state flags so the sidecar call leaves zero trace on the main chat request.
    state = getattr(request, "state", None)
    had_bf = hasattr(state, "bypass_filter") if state is not None else False
    old_bf = getattr(state, "bypass_filter", None) if had_bf else None
    had_bsp = hasattr(state, "bypass_system_prompt") if state is not None else False
    old_bsp = getattr(state, "bypass_system_prompt", None) if had_bsp else None
    had_meta = hasattr(state, "metadata") if state is not None else False
    old_meta = getattr(state, "metadata", None) if had_meta else None
    try:
        resp = await generate_chat_completion(
            request=request,
            form_data=form_data,
            user=user_obj,
            bypass_filter=True,
            bypass_system_prompt=True,
        )
    finally:
        if state is not None:
            if had_bf:
                state.bypass_filter = old_bf
            elif hasattr(state, "bypass_filter"):
                delattr(state, "bypass_filter")
            if had_bsp:
                state.bypass_system_prompt = old_bsp
            elif hasattr(state, "bypass_system_prompt"):
                delattr(state, "bypass_system_prompt")
            if had_meta:
                state.metadata = old_meta
            elif hasattr(state, "metadata"):
                delattr(state, "metadata")

    return _extract_assistant_message_from_owui_response(resp)


def _format_kos_tag_specs(applied_bindings: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Map applied DB III bindings to deduplicated (tag_name, owui_color) pairs."""
    specs: List[Tuple[str, str]] = []
    seen: set = set()
    for binding in applied_bindings:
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


async def _project_kos_to_open_webui(
    chat_id: str,
    applied_bindings: List[Dict[str, Any]],
    user: Optional[Dict[str, Any]],
    emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    *,
    sync_tags: bool,
    mark_title_badge: bool,
) -> Dict[str, Any]:
    """One-way projection of confirmed KOS anchors into Open WebUI native Tags and optional title badge.

    Never mutates L1 or DB III; gracefully no-ops on incognito chats or outside an Open WebUI host.
    """
    summary: Dict[str, Any] = {
        "tags_synced": [],
        "title_updated": False,
        "skipped_reason": None,
    }
    if not sync_tags and not mark_title_badge:
        summary["skipped_reason"] = "disabled"
        return summary
    if not chat_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        summary["skipped_reason"] = "unlisted_chat"
        return summary

    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
        from open_webui.models.tags import Tags  # type: ignore[import-not-found]
    except Exception:
        summary["skipped_reason"] = "host_unavailable"
        return summary

    user_id = str(user.get("id") or "").strip() if isinstance(user, dict) else ""

    if sync_tags:
        specs = _format_kos_tag_specs(applied_bindings)
        if specs:
            try:
                existing_models = await Tags.get_tags_by_resource("chat", chat_id)
            except Exception:
                existing_models = []
            preserved = [
                str(getattr(t, "name", "") or "").strip()
                for t in (existing_models or [])
                if str(getattr(t, "name", "") or "").strip()
                and not str(getattr(t, "name", "") or "").strip().startswith(_KOS_TAG_PREFIXES)
            ]
            new_kos_names = [name for name, _ in specs]
            merged_names = list(dict.fromkeys([*preserved, *new_kos_names]))
            try:
                if user_id:
                    await Tags.set_resource_tags("chat", chat_id, merged_names, user_id)
                else:
                    await Chats.update_chat_tags_by_id(chat_id, merged_names)
                if user_id:
                    for tag_name, color in specs:
                        try:
                            await Tags.update_tag_color_by_name_and_user_id(tag_name, user_id, color)
                        except Exception:
                            pass
                summary["tags_synced"] = new_kos_names
                if emitter is not None:
                    await emitter({"type": "chat:tags", "data": merged_names})
            except Exception as exc:
                summary["tags_error"] = str(exc)[:160]

    if mark_title_badge:
        try:
            current_title = await Chats.get_chat_title_by_id(chat_id)
            if isinstance(current_title, str) and current_title.strip():
                stripped = current_title.strip()
                if not stripped.startswith(_ATTACHED_TITLE_BADGE.strip()):
                    new_title = f"{_ATTACHED_TITLE_BADGE}{stripped}"
                    updated = await Chats.update_chat_title_by_id(chat_id, new_title)
                    if updated is not None:
                        summary["title_updated"] = True
                        summary["new_title"] = new_title
                        if emitter is not None:
                            await emitter({"type": "chat:title", "data": new_title})
        except Exception as exc:
            summary["title_error"] = str(exc)[:160]

    return summary


class Action:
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
                "Base URL used when writing the /map link, as seen FROM YOUR BROWSER. "
                "Leave empty to reuse kos_api_url; set http://127.0.0.1:8787 when Open WebUI runs in Docker"
            ),
        )
        retrieval_mode: str = Field(
            default="hybrid",
            description="Pre-warm retrieval mode: hybrid | bm25 | vector",
        )
        top_k_per_facet: int = Field(default=6, ge=1, le=20)
        max_steps: int = Field(
            default=4,
            ge=1,
            le=8,
            description="Maximum autonomous retrieval + tree-drill LLM steps before commit",
        )
        use_host_model: bool = Field(
            default=True,
            description=(
                "Reuse Open WebUI's configured model via internal generate_chat_completion (zero extra API key). "
                "Set False to delegate LLM calls to kos-engine /v1/bridge/attach/auto."
            ),
        )
        sidecar_model_id: str = Field(
            default="",
            description="Optional override model id for the sidecar loop; empty = use current chat's base model",
        )
        llm_base_url: str = Field(
            default="",
            description="Optional OpenAI-compatible/Ollama URL when use_host_model=False",
        )
        llm_api_key: str = Field(
            default="",
            description="Optional API key when use_host_model=False",
        )
        llm_model: str = Field(
            default="",
            description="Optional model name when use_host_model=False",
        )
        sync_owui_tags: bool = Field(
            default=True,
            description=(
                "One-way project confirmed 5-facet KOS anchors to Open WebUI native colored Tags "
                "(域·/活·/法·/物·/姿·) for Ctrl+K multi-tag AND search and Folder Board grouping."
            ),
        )
        mark_attached_badge_in_title: bool = Field(
            default=False,
            description="Optional: prepend '✦ ' to the Open WebUI chat title after a successful KOS mount.",
        )
        timeout_seconds: float = Field(default=30.0, ge=2.0, le=180.0)

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        llm_caller: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Awaitable[Dict[str, Any]]]] = None,
    ) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client
        self._injected_llm_caller = llm_caller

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

    async def _get_session_by_external(self, chat_id: str) -> Optional[Dict[str, Any]]:
        if not chat_id:
            return None
        try:
            result = await self._request_json(
                "GET",
                "/v1/bridge/sessions/by-external",
                params={"source_client": "open_webui", "external_session_id": chat_id},
            )
        except Exception:
            return None
        return result if isinstance(result, dict) else None

    async def _emit_status(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        description: str,
        done: bool = False,
    ) -> None:
        if emitter is not None:
            # The flag marks this entry as ours; the next run removes exactly these.
            await emitter(
                {
                    "type": "status",
                    "data": {"description": description, "done": done, _KOS_STATUS_FLAG: True},
                }
            )

    async def _emit_notification(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        content: str,
        level: str = "info",
    ) -> None:
        if emitter is not None:
            await emitter({"type": "notification", "data": {"type": level, "content": content}})

    async def action(
        self,
        body: Dict[str, Any],
        __user__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        __request__: Any = None,
        __model__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run session-unrelated autonomous KOS mount: zero new bubbles, compact StatusHistory UI.

        A repeated run on the same message replaces the previous status trail instead of
        stacking below it: the stored trail is cleared before the run, and when anything was
        cleared the response carries `messages[]` so the open tab also drops its stale copy
        (the tab saves its in-memory history back to the database when the action returns).
        """
        chat_id = str(body.get("chat_id") or "").strip()
        message_id = str(body.get("id") or "").strip()
        generation = await _reply_generation(chat_id, message_id)
        branch_context = await _host_branch_context(chat_id, message_id)
        sync_message_ids: List[str] = []

        # Clicking a new regenerated sibling (or an edited user-message branch) starts a
        # fresh mount: remove the old DB III record, tags, title badge and KOS status
        # trails, then attach this branch once.
        if generation is not None and chat_id:
            existing = await self._get_session_by_external(chat_id)
            if _should_reset_session(existing, generation, branch_context):
                try:
                    await self._request_json(
                        "DELETE",
                        "/v1/bridge/sessions/by-external",
                        params={
                            "source_client": "open_webui",
                            "external_session_id": chat_id,
                            "reclaim_activation": "true",
                        },
                    )
                except Exception as exc:
                    err = str(exc)
                    await self._emit_status(
                        __event_emitter__, f"KOS 重置旧挂载失败：{err[:140]}", done=True
                    )
                    await self._emit_notification(
                        __event_emitter__, f"KOS 重置旧挂载失败：{err}", level="error"
                    )
                    return {"status": "failed", "error": err, "trace_events": []}
                erased = await _erase_kos_projection(chat_id, __user__, __event_emitter__)
                sync_message_ids.extend(erased.get("status_message_ids") or [])

        cleared = await _clear_previous_kos_status(chat_id, message_id)
        if cleared and message_id:
            sync_message_ids.append(message_id)

        result = await self._run_attach(body, __user__, __event_emitter__, __request__, __model__)

        if sync_message_ids:
            sync = await _status_history_sync_many(chat_id, sync_message_ids, body)
            if sync:
                result = {**result, **sync}
        return result

    async def _run_attach(
        self,
        body: Dict[str, Any],
        __user__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        __request__: Any = None,
        __model__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        messages = body.get("messages") or []
        session_payload, query_text = _build_session_and_query(body, messages)
        # The host chat title wins over the "first user message[:60]" fallback above.
        await _apply_host_chat_title(session_payload, session_payload["external_session_id"])
        session_payload["metadata"] = {
            **(session_payload.get("metadata") or {}),
            "regeneration_index": await _reply_generation(
                str(body.get("chat_id") or "").strip(),
                str(body.get("id") or "").strip(),
            ),
            _ASSISTANT_MESSAGE_ID_KEY: str(body.get("id") or "").strip() or None,
        }
        if not query_text:
            await self._emit_notification(__event_emitter__, "当前会话没有可供挂载的对话内容。", level="warning")
            return {"status": "empty", "message": "未找到可供挂载的对话内容。"}

        map_url = f"{(self.valves.public_map_base or self.valves.kos_api_url).rstrip('/')}/map"
        traces: List[str] = []

        try:
            if not self.valves.use_host_model and self._injected_llm_caller is None:
                await self._emit_status(__event_emitter__, "正在由 kos-engine 侧车自主检索并挂载…", done=False)
                direct = await self._post_json(
                    "/v1/bridge/attach/auto",
                    {
                        "session": session_payload,
                        "query_text": query_text,
                        "mode": self.valves.retrieval_mode,
                        "top_k_per_facet": self.valves.top_k_per_facet,
                        "max_steps": self.valves.max_steps,
                        "llm_base_url": self.valves.llm_base_url or None,
                        "llm_api_key": self.valves.llm_api_key or None,
                        "llm_model": self.valves.llm_model or None,
                    },
                )
                traces.extend(direct.get("trace_events") or [])
                if direct.get("status") != "committed" or not direct.get("result"):
                    err = direct.get("error") or "自主挂载未完成"
                    await self._emit_status(__event_emitter__, f"KOS 自主挂载失败：{err}", done=True)
                    await self._emit_notification(__event_emitter__, f"KOS 自主挂载失败：{err}", level="error")
                    return {"status": "failed", "error": err, "trace_events": traces}
                result = direct["result"]
                rationale = direct.get("rationale")
            else:
                await self._emit_status(__event_emitter__, "KOS 自主挂载：正在预热五维候选与分类目录骨架…", done=False)
                prep = await self._post_json(
                    "/v1/bridge/attach/auto/prepare",
                    {
                        "query_text": query_text,
                        "mode": self.valves.retrieval_mode,
                        "top_k_per_facet": self.valves.top_k_per_facet,
                        "max_steps": self.valves.max_steps,
                    },
                )
                if prep.get("trace_event"):
                    traces.append(prep["trace_event"])
                    await self._emit_status(__event_emitter__, prep["trace_event"], done=False)

                sidecar_messages: List[Dict[str, Any]] = list(prep["messages"])
                sidecar_tools: List[Dict[str, Any]] = list(prep["tools"])
                target_model = _resolve_target_model_id(self.valves.sidecar_model_id, body, __model__)

                result = None
                rationale = None
                for step in range(1, self.valves.max_steps + 1):
                    await self._emit_status(
                        __event_emitter__,
                        f"KOS 自主挂载（第 {step}/{self.valves.max_steps} 步）：自主分析与按需树形下钻…",
                        done=False,
                    )
                    if self._injected_llm_caller is not None:
                        assistant_msg = await self._injected_llm_caller(sidecar_messages, sidecar_tools)
                    else:
                        assistant_msg = await _call_open_webui_host_llm(
                            __request__, __user__, target_model, sidecar_messages, sidecar_tools
                        )
                    sidecar_messages.append(assistant_msg)
                    step_res = await self._post_json(
                        "/v1/bridge/attach/auto/step",
                        {
                            "session": session_payload,
                            "assistant_message": assistant_msg,
                            "step": step,
                            "max_steps": self.valves.max_steps,
                        },
                    )
                    for ev in step_res.get("trace_events") or []:
                        traces.append(ev)
                        await self._emit_status(__event_emitter__, ev, done=False)

                    if step_res.get("status") == "committed":
                        result = step_res.get("result")
                        rationale = step_res.get("rationale")
                        break
                    if step_res.get("status") == "failed":
                        err = step_res.get("error") or "自主挂载失败"
                        await self._emit_status(__event_emitter__, f"KOS 自主挂载失败：{err}", done=True)
                        await self._emit_notification(__event_emitter__, f"KOS 自主挂载失败：{err}", level="error")
                        return {"status": "failed", "error": err, "trace_events": traces}
                    sidecar_messages.extend(step_res.get("tool_messages") or [])

                if not result:
                    err = f"在 {self.valves.max_steps} 步内未能完成挂载。"
                    await self._emit_status(__event_emitter__, f"KOS 自主挂载失败：{err}", done=True)
                    await self._emit_notification(__event_emitter__, f"KOS 自主挂载失败：{err}", level="error")
                    return {"status": "failed", "error": err, "trace_events": traces}

            applied = result.get("applied_bindings") or []
            # Tags are a projection of the session's whole DB III anchor set. With the
            # auto-attach replace-all contract this equals |applied|, but reading it from
            # the persisted session also keeps mixed manual/auto mounts consistent.
            projection_bindings = (result.get("session") or {}).get("mappings") or applied
            projection = await _project_kos_to_open_webui(
                session_payload["external_session_id"],
                projection_bindings,
                __user__,
                __event_emitter__,
                sync_tags=self.valves.sync_owui_tags,
                mark_title_badge=self.valves.mark_attached_badge_in_title,
            )
            facets_hit = len({b.get("facet_type") for b in applied})
            compact_tags = " · ".join(
                f"{b['facet_type']}:{b.get('canonical_label') or b['node_id']}" for b in applied[:5]
            )
            if len(applied) > 5:
                compact_tags += f" 等 {len(applied)} 项"
            synced_count = len(projection.get("tags_synced") or [])
            tag_suffix = f" · 已同步 {synced_count} 个原生标签" if synced_count else ""
            final_status = f"已自动挂载至 Human KOS（{facets_hit} 维 · {len(applied)} 锚点{tag_suffix}）：{compact_tags}"
            # StatusHistory is excluded from Open WebUI MESSAGE_REPLAY_KEYS -> 100% session-unrelated.
            await self._emit_status(__event_emitter__, final_status, done=True)
            await self._emit_notification(
                __event_emitter__,
                f"已自动挂载 {len(applied)} 个五维锚点{tag_suffix}（可在 2D 地图 {map_url} 查看或撤销）",
                level="success",
            )
            return {
                "status": "committed",
                "session_uid": result["session"]["session_uid"],
                "applied_count": len(applied),
                "applied_bindings": applied,
                "rationale": rationale,
                "map_url": map_url,
                "trace_events": traces,
                "owui_projection": projection,
            }
        except Exception as exc:
            err = str(exc)
            await self._emit_status(__event_emitter__, f"KOS 自主挂载异常：{err[:140]}", done=True)
            await self._emit_notification(__event_emitter__, f"KOS 自主挂载异常：{err[:140]}", level="error")
            return {"status": "failed", "error": err, "trace_events": traces}
