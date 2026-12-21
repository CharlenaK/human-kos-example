"""
title: Human KOS Five-Facet /attach Filter
author: Human KOS Phase 3 Reference Adapter
version: 0.7.0
license: MIT
description: Zero-fork Open WebUI v0.14.3 Filter Function for session-unrelated autonomous /attach (hybrid + taxonomy tree drill-down), /attach-manual + /attach confirm fallback, /attach detach revocation (tags and status trail collapse, shared tag labels kept), deterministic /attach gc, B1 collapsible bubbles, idempotent KOS commands on regenerated replies, inherited session-level KOS status on regenerated siblings and edited user-message branches, DB III assistant_message_id metadata, automatic KOS command history stripping from normal LLM turns, auto-attach anchor replacement, and tag projection from the full DB III mapping set.
"""

from __future__ import annotations

import json
import re
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field

_ATTACH_CONFIRM_RE = re.compile(r"^/attach\s+confirm\s+(.+)$", re.IGNORECASE | re.DOTALL)
_ATTACH_DETACH_RE = re.compile(r"^/attach\s+detach(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_ATTACH_GC_RE = re.compile(r"^/attach\s+gc(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_ATTACH_MANUAL_RE = re.compile(r"^/attach(?:-manual|\s+manual)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_ATTACH_AUTO_RE = re.compile(r"^/attach(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_KOS_CMD_PREFIX_RE = re.compile(r"^/attach(?:-manual)?(?:\s|$)", re.IGNORECASE)
_FACET_ORDER = ("DOMAIN", "ACTIVITY", "PROCESS", "ARTIFACT", "STANCE")

# Open WebUI keeps incognito chats out of the chat list: v0.13.5+ uses `temporary:` and
# older versions used `local:`. A /attach done in such a chat therefore writes a DB III
# row that `Chats.get_chat_list_by_user_id()` can never return, so the `/attach gc scan`
# diff must not read it as "the source chat was deleted" (BUG-10).
_UNLISTED_CHAT_ID_PREFIXES = ("temporary:", "local:")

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

# Reverse side of the projection: a revoked mount must stop looking mounted. Status entries
# carry the same flag the Auto-Attach Action writes, so either side can recognise them; the
# prefixes cover trails written by older builds.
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

# DB III session metadata: the assistant message that produced the current mount.
# Open WebUI has no request-level "edit and send" flag; the host chat tree is the only
# place that distinguishes a new user-message branch (edit + Send) from a later turn.
_ASSISTANT_MESSAGE_ID_KEY = "assistant_message_id"

# Receipts make a KOS command idempotent per (chat_id, user_message_id). Open WebUI
# regenerate creates a new assistant sibling but reuses the same user message, so the
# Filter sees the /attach* text again. The result text is reused instead of executing
# the command twice (BUG-19). Guest/receipt text lives on the user message meta; the
# in-memory cache is the fallback for temporary chats and host-less callers.
_KOS_COMMAND_RECEIPT_KEY = "kos_command_receipt"
_REPLAY_FALLBACK_TEXT = (
    "<details>\n<summary>Human KOS 命令已执行过，重新生成未重复执行</summary>\n\n"
    "- 为避免重复写入，本次沿用该会话此前的 Human KOS 命令结果。\n"
    "</details>"
)
_COMMAND_RESULTS: "OrderedDict[tuple[str, str], tuple[float, str, str]]" = OrderedDict()
_COMMAND_RESULTS_TTL_SECONDS = 24 * 60 * 60
_COMMAND_RESULTS_MAX = 256

_GC_AUTHORITY_NOTE = (
    "该动作已由插件在本次模型调用之前执行完毕（Filter 的 inlet 先于模型运行）。"
    "你现在能查到的任何统计或清单都已经是执行后的状态，因此不要调用工具去“核对”，"
    "不要否认、质疑或改写该结果；请只用一句话向用户确认，不要复述数字。"
)

# Deterministic outlet payload keyed by chat_id (used by autonomous /attach, /attach confirm,
# and /attach gc). inlet runs before the model and outlet after it; this lets outlet render
# a deterministic B1 collapsible summary regardless of what the stripped downstream turn echoes.
_DETERMINISTIC_PENDING: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_DETERMINISTIC_PENDING_TTL_SECONDS = 15 * 60
_DETERMINISTIC_PENDING_MAX = 64

_GC_OVERRIDE_SUFFIX = (
    "（本回合的命令由 Human KOS 插件在生成之前确定性执行，模型未参与判定，"
    "以上插件输出即为本次操作的唯一结论。）"
)


def _remember_deterministic_text(chat_id: str, text: str) -> None:
    if not chat_id:
        return
    now = time.time()
    _DETERMINISTIC_PENDING[chat_id] = (now, text)
    while len(_DETERMINISTIC_PENDING) > _DETERMINISTIC_PENDING_MAX:
        _DETERMINISTIC_PENDING.popitem(last=False)


def _take_deterministic_text(chat_id: str) -> Optional[str]:
    item = _DETERMINISTIC_PENDING.pop(chat_id, None)
    if not item:
        return None
    recorded_at, text = item
    if time.time() - recorded_at > _DETERMINISTIC_PENDING_TTL_SECONDS:
        return None
    return text


def _strip_model_tools(body: Dict[str, Any]) -> None:
    """Remove every tool surface from one request so the model cannot self-verify or double-write."""
    for key in ("tool_ids", "tools", "tool_servers"):
        if key in body:
            body[key] = [] if isinstance(body[key], list) else None


def _body_metadata(body: Dict[str, Any]) -> Dict[str, Any]:
    metadata = body.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _user_message_id(body: Dict[str, Any]) -> str:
    metadata = _body_metadata(body)
    user_message_id = metadata.get("user_message_id")
    if isinstance(user_message_id, str) and user_message_id:
        return user_message_id
    user_message = metadata.get("user_message")
    if isinstance(user_message, dict) and isinstance(user_message.get("id"), str):
        return user_message["id"]
    return ""


def _reply_generation(body: Dict[str, Any]) -> Optional[int]:
    """1-based assistant-sibling ordinal for this request, or None when the client has none.

    Open WebUI sends the current user message (with its childrenIds) in metadata. The first
    reply is 1, the first regenerated sibling is 2, and so on.
    """
    metadata = _body_metadata(body)
    assistant_id = metadata.get("message_id") or body.get("id")
    user_message = metadata.get("user_message")
    if not isinstance(user_message, dict) or not isinstance(assistant_id, str):
        return None
    children = user_message.get("childrenIds")
    if not isinstance(children, list) or assistant_id not in children:
        return None
    try:
        return children.index(assistant_id) + 1
    except ValueError:
        return None


def _assistant_message_id(body: Dict[str, Any]) -> Optional[str]:
    metadata = _body_metadata(body)
    assistant_id = metadata.get("message_id") or body.get("id")
    return assistant_id if isinstance(assistant_id, str) and assistant_id else None


async def _user_message_has_siblings(
    chat_id: str,
    user_message_id: str,
    user_message: Optional[Dict[str, Any]] = None,
) -> bool:
    """True when this user message was sent as a new branch (Open WebUI edit + Send).

    Open WebUI keeps the old user message and creates a new one under the edited
    message's parent, so the two are user-message siblings. A normal new turn creates
    the only user child of the latest assistant. There is no request-level edit flag;
    the host tree is the only place that distinguishes the two. The check reads one
    parent row for normal turns and the whole map only for a root-level user message.
    """
    if not chat_id or not user_message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return False
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
    except Exception:
        return False
    parent_id: Any = None
    parent_known = isinstance(user_message, dict) and "parentId" in user_message
    if parent_known:
        parent_id = user_message.get("parentId")
    else:
        try:
            current = await Chats.get_message_by_id_and_message_id(chat_id, user_message_id)
        except Exception:
            return False
        if not isinstance(current, dict) or current.get("role") != "user":
            return False
        parent_id = current.get("parentId")
    if isinstance(parent_id, str) and parent_id:
        try:
            parent = await Chats.get_message_by_id_and_message_id(chat_id, parent_id)
        except Exception:
            return False
        if not isinstance(parent, dict):
            return False
        children = parent.get("childrenIds")
        if not isinstance(children, list):
            return False
        for child_id in children:
            if not isinstance(child_id, str) or not child_id or child_id == user_message_id:
                continue
            try:
                sibling = await Chats.get_message_by_id_and_message_id(chat_id, child_id)
            except Exception:
                continue
            # Timers/subagents write internal user messages into the same tree; they are
            # not edited branches and must not make an ordinary turn look like one.
            meta = sibling.get("meta") if isinstance(sibling, dict) else None
            if (
                isinstance(sibling, dict)
                and sibling.get("role") == "user"
                and not (isinstance(meta, dict) and meta.get("internal") is True)
            ):
                return True
        return False
    # Root-level user message: Open WebUI has no virtual root node, so find the other
    # root user messages from the message map.
    try:
        messages = await Chats.get_messages_map_by_chat_id(chat_id)
    except Exception:
        return False
    if not isinstance(messages, dict):
        return False
    return any(
        other_id != user_message_id
        and isinstance(node, dict)
        and node.get("role") == "user"
        and node.get("parentId") is None
        and not (
            isinstance(node.get("meta"), dict)
            and node.get("meta", {}).get("internal") is True
        )
        for other_id, node in messages.items()
    )


def _is_side_effecting_command(user_text: str) -> bool:
    """Commands whose inlet branch writes to DB III or Open WebUI (manual proposal is read-only)."""
    return bool(
        _ATTACH_CONFIRM_RE.match(user_text)
        or _ATTACH_DETACH_RE.match(user_text)
        or _ATTACH_GC_RE.match(user_text)
        or _ATTACH_AUTO_RE.match(user_text)
    )


def _prune_command_results() -> None:
    now = time.time()
    for key in list(_COMMAND_RESULTS):
        if now - _COMMAND_RESULTS[key][0] > _COMMAND_RESULTS_TTL_SECONDS:
            _COMMAND_RESULTS.pop(key, None)
    while len(_COMMAND_RESULTS) > _COMMAND_RESULTS_MAX:
        _COMMAND_RESULTS.popitem(last=False)


def _memory_command_receipt(chat_id: str, user_message_id: str) -> Optional[Dict[str, str]]:
    if not chat_id or not user_message_id:
        return None
    _prune_command_results()
    item = _COMMAND_RESULTS.get((chat_id, user_message_id))
    if not item:
        return None
    _, command, text = item
    return {"command": command, "text": text}


def _remember_memory_command_receipt(
    chat_id: str, user_message_id: str, command: str, text: str
) -> None:
    if not chat_id or not user_message_id:
        return
    _COMMAND_RESULTS[(chat_id, user_message_id)] = (time.time(), command, text)
    _COMMAND_RESULTS.move_to_end((chat_id, user_message_id))
    _prune_command_results()


async def _host_command_receipt(chat_id: str, user_message_id: str) -> Optional[Dict[str, Any]]:
    if not chat_id or not user_message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return None
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        message = await Chats.get_message_by_id_and_message_id(chat_id, user_message_id)
    except Exception:
        return None
    if not isinstance(message, dict):
        return None
    meta = message.get("meta")
    if not isinstance(meta, dict):
        return None
    receipt = meta.get(_KOS_COMMAND_RECEIPT_KEY)
    return receipt if isinstance(receipt, dict) else None


async def _load_command_receipt(
    chat_id: str, user_message_id: str
) -> Optional[Dict[str, Any]]:
    receipt = await _host_command_receipt(chat_id, user_message_id)
    if receipt is None:
        receipt = _memory_command_receipt(chat_id, user_message_id)
    return receipt


async def _save_command_receipt(
    chat_id: str, user_message_id: str, command: str, text: str
) -> None:
    _remember_memory_command_receipt(chat_id, user_message_id, command, text)
    if not chat_id or not user_message_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
        return
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        message = await Chats.get_message_by_id_and_message_id(chat_id, user_message_id)
        if not isinstance(message, dict):
            return
        meta = dict(message.get("meta") or {})
        meta[_KOS_COMMAND_RECEIPT_KEY] = {"command": command, "text": text}
        await Chats.upsert_message_to_chat_by_id_and_message_id(
            chat_id, user_message_id, {"meta": meta}
        )
    except Exception:
        return


async def _previous_sibling_text(chat_id: str, body: Dict[str, Any]) -> Optional[str]:
    """Text of the most recent older assistant sibling, used for pre-receipt command turns."""
    metadata = _body_metadata(body)
    assistant_id = metadata.get("message_id") or body.get("id")
    user_message = metadata.get("user_message")
    if not isinstance(user_message, dict) or not isinstance(assistant_id, str):
        return None
    children = user_message.get("childrenIds")
    if not isinstance(children, list) or assistant_id not in children:
        return None
    try:
        current_index = children.index(assistant_id)
    except ValueError:
        return None
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]
    except Exception:
        return None
    for sibling_id in reversed(children[:current_index]):
        if not isinstance(sibling_id, str) or not sibling_id:
            continue
        try:
            message = await Chats.get_message_by_id_and_message_id(chat_id, sibling_id)
        except Exception:
            return None
        if isinstance(message, dict):
            text = _content_to_text(message.get("content", ""))
            if text:
                return text
    return None


def _shape_deterministic_replay(body: Dict[str, Any], note: str) -> Dict[str, Any]:
    _strip_model_tools(body)
    body["messages"] = [
        {"role": "system", "content": f"[Human KOS] {note} 请只回复“已沿用”。"},
        {"role": "user", "content": "OK"},
    ]
    body["max_tokens"] = 16
    return body


async def _host_chat_title(chat_id: str) -> Optional[str]:
    """Read the authoritative Open WebUI chat title, or return None when unavailable.

    `body["metadata"]["title"]` is routinely absent in Filter payloads, so DB III used to
    store the first user message truncated to 60 chars as the session title — a truncated
    prompt, not the conversation's title. Temporary/incognito chats have no host row, and
    every failure falls back to the existing heuristic instead of breaking the mount.
    The optional attached badge (`✦ `) is a host-only display marker and is stripped.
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


def _extract_last_user_text(messages: List[Dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return _content_to_text(msg.get("content", ""))
    return ""


def strip_kos_command_turns(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove historical /attach* user commands and their immediately following assistant replies.

    Applied on normal chat turns (so KOS commands remain session-unrelated and never pollute
    subsequent LLM context) and when building excerpts for /attach itself.
    """
    cleaned: List[Dict[str, Any]] = []
    skip_next_assistant = False
    for msg in messages:
        role = str(msg.get("role") or "")
        text = _content_to_text(msg.get("content", ""))
        if role == "user" and _KOS_CMD_PREFIX_RE.match(text):
            skip_next_assistant = True
            continue
        if skip_next_assistant and role == "assistant":
            skip_next_assistant = False
            continue
        skip_next_assistant = False
        cleaned.append(msg)
    return cleaned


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
        "[Human KOS /attach-manual 五维正交分面隔离候选（来自独立只读 L1 + kos-engine）]",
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


def _format_collapsible_auto_attach(
    result: Dict[str, Any],
    map_url: str,
    traces: List[str],
    rationale: Optional[str],
) -> str:
    """Format a compact B1 collapsible summary (<details>) reminiscent of DSH /compact."""
    applied = result.get("applied_bindings") or []
    facets_hit = len({b.get("facet_type") for b in applied})
    uid = result.get("session", {}).get("session_uid", "")
    short_tags = " · ".join(
        f"{b['facet_type']}:{b.get('canonical_label') or b['node_id']}" for b in applied[:4]
    )
    if len(applied) > 4:
        short_tags += f" 等 {len(applied)} 项"
    summary_line = f"Human KOS 已自动挂载（{facets_hit} 维 · {len(applied)} 锚点）：{short_tags}"
    detail_lines: List[str] = [
        f"- 会话记录：`{uid}`（`binding_source=auto_attach`，不进入后续对话上下文）",
        f"- 2D 知识世界地图：<{map_url}>（可在地图工作台查看或撤销）",
    ]
    if rationale:
        detail_lines.append(f"- 挂载理由：{rationale}")
    detail_lines.append("")
    for b in applied:
        lbl = b.get("canonical_label") or b.get("node_id")
        detail_lines.append(
            f"- **[{b['facet_type']}]** `{b['node_id']}` **{lbl}** — {b.get('breadcrumb_path', '')}"
        )
    if traces:
        detail_lines.append("")
        detail_lines.append("**检索与决策轨迹**")
        for t in traces:
            detail_lines.append(f"- {t}")
    boundary = result.get("license_boundary") or {}
    if boundary.get("share_alike_triggered"):
        detail_lines.append(f"\n> ShareAlike 合规提示：{boundary.get('summary', '')}")
    detail_lines.append("")
    detail_lines.append("_如需人工精细调整，可随时使用 `/attach-manual` + `/attach confirm ...`。_")
    return f"<details>\n<summary>{summary_line}</summary>\n\n" + "\n".join(detail_lines) + "\n</details>"


def _extract_assistant_message_from_owui_response(resp: Any) -> Dict[str, Any]:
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


def _is_kos_status_entry(entry: Any) -> bool:
    """True for a status entry written when this chat was mounted (flagged or legacy)."""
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


def _revocation_note(mappings_removed: int) -> str:
    if mappings_removed > 0:
        return f"已撤销该会话的 KOS 挂载（回收 {mappings_removed} 条映射）"
    return "已撤销该会话的 KOS 挂载"


async def _revoke_kos_projection(
    chat_id: str,
    user: Optional[Dict[str, Any]],
    note: str,
    emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Undo the one-way projection: unlink the KOS tags and collapse the KOS trail to *note*.

    Only this chat loses the tag links; Open WebUI deletes a tag row solely when nothing
    references it any more, so a label another session still uses keeps existing for that
    session. Temporary chats and a missing host safely skip the cleanup.
    """
    summary: Dict[str, Any] = {
        "tags_removed": [],
        "tags_kept": [],
        "trail_messages": 0,
        "title_unbadged": False,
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

    if user_id:
        try:
            existing = await Tags.get_tags_by_resource("chat", chat_id)
        except Exception:
            existing = []
        names = [str(getattr(t, "name", "") or "").strip() for t in (existing or [])]
        kos_names = [name for name in names if name and name.startswith(_KOS_TAG_PREFIXES)]
        kept_names = [name for name in names if name and not name.startswith(_KOS_TAG_PREFIXES)]
        if kos_names:
            try:
                # set_resource_tags() removes this chat links and drops only the tag rows
                # that no other resource references any more (shared labels stay).
                await Tags.set_resource_tags("chat", chat_id, kept_names, user_id)
                summary["tags_removed"] = kos_names
                summary["tags_kept"] = kept_names
                if emitter is not None:
                    await emitter({"type": "chat:tags", "data": kept_names})
            except Exception as exc:
                summary["tags_error"] = str(exc)[:160]

    try:
        messages_map = await ChatMessages.get_messages_map_by_chat_id(chat_id) or {}
    except Exception:
        messages_map = {}
    for message_id, message in messages_map.items():
        history = message.get("statusHistory")
        if not isinstance(history, list) or not history:
            continue
        kept = [entry for entry in history if not _is_kos_status_entry(entry)]
        if len(kept) == len(history):
            continue
        kept.append({"description": note, "done": True, _KOS_STATUS_FLAG: True})
        try:
            await Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id, message_id, {"statusHistory": kept}
            )
            summary["trail_messages"] += 1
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
                    summary["title_unbadged"] = True
                    if emitter is not None:
                        await emitter({"type": "chat:title", "data": new_title})
    except Exception:
        pass

    return summary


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
            default=6,
            ge=1,
            le=20,
            description="Maximum isolated candidates returned per facet",
        )
        max_auto_steps: int = Field(
            default=4,
            ge=1,
            le=8,
            description="Maximum sidecar LLM steps for autonomous /attach",
        )
        use_host_model: bool = Field(
            default=True,
            description=(
                "Reuse Open WebUI's configured model for sidecar autonomous /attach (zero extra API key). "
                "Set False to call kos-engine /v1/bridge/attach/auto directly."
            ),
        )
        sidecar_model_id: str = Field(
            default="",
            description="Optional override model id for sidecar autonomous /attach; empty = current base model",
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
        strip_kos_history: bool = Field(
            default=True,
            description=(
                "Strip prior /attach* command turns and their replies from body['messages'] on normal turns "
                "so KOS operations stay session-unrelated and never pollute main LLM context."
            ),
        )
        timeout_seconds: float = Field(
            default=30.0,
            ge=1.0,
            le=180.0,
            description="HTTP request timeout to kos-engine",
        )
        auto_premount: bool = Field(
            default=False,
            description="Optional silent read-only 5-facet grounding without /attach prefix",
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
        unlisted_session_ttl_days: int = Field(
            default=30,
            ge=0,
            le=3650,
            description=(
                "Days a temporary:/local: chat may stay in DB III before /attach gc scan marks it "
                "for review. The pass only marks; /attach gc confirm still owns the delete. "
                "0 disables the TTL pass"
            ),
        )

    class UserValves(BaseModel):
        enabled: bool = Field(default=True, description="Enable /attach filter for this user")

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        llm_caller: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Awaitable[Dict[str, Any]]]] = None,
    ) -> None:
        self.valves = self.Valves()
        self._injected_client = http_client
        self._injected_llm_caller = llm_caller

    async def _emit_status(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        description: str,
        done: bool = True,
    ) -> None:
        if emitter is not None:
            await emitter(
                {
                    "type": "status",
                    "data": {
                        "description": description,
                        "done": done,
                        _KOS_STATUS_FLAG: True,
                    },
                }
            )

    async def _emit_message(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        content: str,
    ) -> None:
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

    async def _emit_inherited_mount_status(
        self,
        chat_id: str,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        reason: str = "重新生成继承",
    ) -> None:
        session = await self._get_session_by_external(chat_id)
        if not isinstance(session, dict):
            return
        mappings = [m for m in (session.get("mappings") or []) if isinstance(m, dict)]
        if not mappings:
            return
        facets = {str(m.get("facet_type") or "").strip().upper() for m in mappings}
        facets.discard("")
        labels = " · ".join(
            f"{m.get('facet_type')}:{m.get('canonical_label') or m.get('node_id')}"
            for m in mappings[:5]
        )
        if len(mappings) > 5:
            labels += f" 等 {len(mappings)} 项"
        description = (
            f"Human KOS 会话已挂载（{len(facets)} 维 · {len(mappings)} 锚点，{reason}）"
            + (f"：{labels}" if labels else "")
        )
        await self._emit_status(emitter, description, done=True)

    async def _maybe_reuse_command_result(
        self,
        body: Dict[str, Any],
        chat_id: str,
        user_message_id: str,
        user_text: str,
        generation: Optional[int],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> Optional[Dict[str, Any]]:
        if not _is_side_effecting_command(user_text):
            return None
        receipt = await _load_command_receipt(chat_id, user_message_id)
        text: Optional[str] = None
        if isinstance(receipt, dict):
            if str(receipt.get("command") or "") != user_text:
                # The user edited the command in place; this is a new command, not a replay.
                return None
            candidate = str(receipt.get("text") or "").strip()
            text = candidate or _REPLAY_FALLBACK_TEXT
        elif generation is not None and generation > 1:
            # Pre-fix command turns have no receipt; reuse the older sibling's deterministic text.
            text = await _previous_sibling_text(chat_id, body) or _REPLAY_FALLBACK_TEXT
            await _save_command_receipt(chat_id, user_message_id, user_text, text)
        else:
            return None
        _remember_deterministic_text(chat_id, text)
        await self._emit_status(
            emitter, "Human KOS：重新生成沿用上次命令结果，未重复执行", done=True
        )
        return _shape_deterministic_replay(body, "本回合的 /attach* 命令此前已执行，本次重新生成不会重复执行。")

    async def _record_command_receipt(
        self, chat_id: str, user_message_id: str, user_text: str
    ) -> None:
        if not chat_id or not user_message_id:
            return
        item = _DETERMINISTIC_PENDING.get(chat_id)
        if not item:
            return
        await _save_command_receipt(chat_id, user_message_id, user_text, item[1])

    def _build_session_and_query(
        self,
        body: Dict[str, Any],
        messages: List[Dict[str, Any]],
        focus_hint: str = "",
    ) -> Tuple[Dict[str, Any], str]:
        cleaned = strip_kos_command_turns(messages)
        chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "owui-session")
        title = _canonical_title(body.get("metadata", {}).get("title") or "")
        if not title or _KOS_CMD_PREFIX_RE.match(title):
            title = next(
                (
                    _canonical_title(_content_to_text(m.get("content", "")))[:60]
                    for m in cleaned
                    if m.get("role") == "user" and _content_to_text(m.get("content", ""))
                ),
                (_canonical_title(focus_hint)[:60] if focus_hint else "未命名挂载会话"),
            )
        transcript = "\n".join(
            f"[{m.get('role', 'user')}] {_content_to_text(m.get('content', ''))}"
            for m in cleaned
            if m.get("role") in ("user", "assistant") and _content_to_text(m.get("content", ""))
        )
        recent = [
            f"[{m.get('role', 'user')}] {_content_to_text(m.get('content', ''))[:700]}"
            for m in cleaned[-8:]
            if m.get("role") in ("user", "assistant") and _content_to_text(m.get("content", ""))
        ]
        parts: List[str] = []
        if focus_hint.strip():
            parts.append(f"用户挂载聚焦提示：{focus_hint.strip()}")
        if recent:
            parts.append("\n".join(recent))
        query_text = "\n\n".join(parts).strip()
        session_payload = {
            "source_client": "open_webui",
            "external_session_id": chat_id,
            "title": title,
            "content_text": transcript or query_text,
            "turn_count": len(cleaned) or 1,
            "metadata": {
                "regeneration_index": _reply_generation(body),
                _ASSISTANT_MESSAGE_ID_KEY: _assistant_message_id(body),
            },
        }
        return session_payload, query_text

    async def _handle_auto_attach(
        self,
        focus_hint: str,
        body: Dict[str, Any],
        messages: List[Dict[str, Any]],
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        request: Any,
        model: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "owui-session")
        session_payload, query_text = self._build_session_and_query(body, messages, focus_hint=focus_hint)
        await _apply_host_chat_title(session_payload, chat_id)
        if not query_text:
            note = "当前会话没有可供挂载的内容，请在对话后输入 `/attach` 或附带主题词如 `/attach 知识图谱`。"
            _remember_deterministic_text(chat_id, note)
            _strip_model_tools(body)
            body["messages"] = [{"role": "system", "content": note}, {"role": "user", "content": "OK"}]
            body["max_tokens"] = 16
            await self._emit_status(emitter, "当前会话为空，未执行挂载", done=True)
            return body

        map_url = f"{(self.valves.public_map_base or self.valves.kos_api_url).rstrip('/')}/map"
        traces: List[str] = []

        try:
            if not self.valves.use_host_model and self._injected_llm_caller is None:
                await self._emit_status(emitter, "KOS 自主挂载：正在由 kos-engine 侧车执行…", done=False)
                direct = await self._post_json(
                    "/v1/bridge/attach/auto",
                    {
                        "session": session_payload,
                        "query_text": query_text,
                        "mode": self.valves.retrieval_mode,
                        "top_k_per_facet": self.valves.top_k_per_facet,
                        "max_steps": self.valves.max_auto_steps,
                        "llm_base_url": self.valves.llm_base_url or None,
                        "llm_api_key": self.valves.llm_api_key or None,
                        "llm_model": self.valves.llm_model or None,
                    },
                )
                traces.extend(direct.get("trace_events") or [])
                if direct.get("status") != "committed" or not direct.get("result"):
                    raise RuntimeError(direct.get("error") or "自主挂载未完成")
                result = direct["result"]
                rationale = direct.get("rationale")
            else:
                await self._emit_status(emitter, "KOS 自主挂载：预热五维候选与分类目录骨架…", done=False)
                prep = await self._post_json(
                    "/v1/bridge/attach/auto/prepare",
                    {
                        "query_text": query_text,
                        "mode": self.valves.retrieval_mode,
                        "top_k_per_facet": self.valves.top_k_per_facet,
                        "max_steps": self.valves.max_auto_steps,
                    },
                )
                if prep.get("trace_event"):
                    traces.append(prep["trace_event"])
                    await self._emit_status(emitter, prep["trace_event"], done=False)

                sidecar_messages: List[Dict[str, Any]] = list(prep["messages"])
                sidecar_tools: List[Dict[str, Any]] = list(prep["tools"])
                target_model = _resolve_target_model_id(self.valves.sidecar_model_id, body, model)

                result = None
                rationale = None
                for step in range(1, self.valves.max_auto_steps + 1):
                    await self._emit_status(
                        emitter,
                        f"KOS 自主挂载（第 {step}/{self.valves.max_auto_steps} 步）：自主分析与按需树形下钻…",
                        done=False,
                    )
                    if self._injected_llm_caller is not None:
                        assistant_msg = await self._injected_llm_caller(sidecar_messages, sidecar_tools)
                    else:
                        assistant_msg = await _call_open_webui_host_llm(
                            request, user, target_model, sidecar_messages, sidecar_tools
                        )
                    sidecar_messages.append(assistant_msg)
                    step_res = await self._post_json(
                        "/v1/bridge/attach/auto/step",
                        {
                            "session": session_payload,
                            "assistant_message": assistant_msg,
                            "step": step,
                            "max_steps": self.valves.max_auto_steps,
                        },
                    )
                    for ev in step_res.get("trace_events") or []:
                        traces.append(ev)
                        await self._emit_status(emitter, ev, done=False)

                    if step_res.get("status") == "committed":
                        result = step_res.get("result")
                        rationale = step_res.get("rationale")
                        break
                    if step_res.get("status") == "failed":
                        raise RuntimeError(step_res.get("error") or "自主挂载失败")
                    sidecar_messages.extend(step_res.get("tool_messages") or [])

                if not result:
                    raise RuntimeError(f"在 {self.valves.max_auto_steps} 步内未能完成挂载")

            applied = result.get("applied_bindings") or []
            # Open WebUI tags mirror the whole DB III anchor set, not only this run's
            # selection (auto-attach replaces the set; manual confirm adds to it).
            projection_bindings = (result.get("session") or {}).get("mappings") or applied
            projection = await _project_kos_to_open_webui(
                chat_id,
                projection_bindings,
                user,
                emitter,
                sync_tags=self.valves.sync_owui_tags,
                mark_title_badge=self.valves.mark_attached_badge_in_title,
            )
            collapsible = _format_collapsible_auto_attach(result, map_url, traces, rationale)
            facets_hit = len({b.get("facet_type") for b in applied})
            synced_count = len(projection.get("tags_synced") or [])
            tag_suffix = f" · 已同步 {synced_count} 个原生标签" if synced_count else ""
            _remember_deterministic_text(chat_id, collapsible)
            await self._emit_status(
                emitter,
                f"已自动挂载至 Human KOS（{facets_hit} 维 · {len(applied)} 锚点{tag_suffix}）",
                done=True,
            )
            _strip_model_tools(body)
            # Minimize the unavoidable downstream Filter model turn; outlet replaces the visible bubble
            # with the deterministic B1 <details> summary and future turns strip this command pair.
            body["messages"] = [
                {
                    "role": "system",
                    "content": (
                        f"[Human KOS 自动挂载完成] 已挂载 {len(applied)} 个五维锚点至 DB III。"
                        "请只回复“已挂载”。"
                    ),
                },
                {"role": "user", "content": "OK"},
            ]
            body["max_tokens"] = 16
            return body
        except Exception as exc:
            err = str(exc)
            fail_md = (
                f"<details>\n<summary>Human KOS 自动挂载失败（点击查看原因）</summary>\n\n"
                f"- 原因：{err}\n"
                f"- 备选：可使用 `/attach-manual` 进行手工检索并确认挂载。\n</details>"
            )
            _remember_deterministic_text(chat_id, fail_md)
            await self._emit_status(emitter, f"KOS 自动挂载失败：{err[:120]}", done=True)
            _strip_model_tools(body)
            body["messages"] = [
                {"role": "system", "content": f"[Human KOS 自动挂载失败] {err}。请只回复“挂载失败”。"},
                {"role": "user", "content": "OK"},
            ]
            body["max_tokens"] = 16
            return body

    async def _revoke_projection_for_rows(
        self,
        rows: List[Dict[str, Any]],
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> int:
        """Clean the Open WebUI projection of DB III rows that were just deleted."""
        cleaned = 0
        for row in rows or []:
            external_id = str(row.get("external_session_id") or "").strip()
            if not external_id:
                continue
            mappings = int(row.get("mappings_removed") or len(row.get("mappings") or []))
            summary = await _revoke_kos_projection(
                external_id, user, _revocation_note(mappings), emitter
            )
            if summary.get("tags_removed") or summary.get("trail_messages"):
                cleaned += 1
        return cleaned

    async def _sweep_orphan_projections(
        self,
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        known: Optional[set] = None,
    ) -> int:
        """Revoke KOS tags/trails on chats whose DB III record no longer exists.

        Deletions made outside Open WebUI (the /map workbench calls the engine HTTP API
        directly) leave the projection behind; this sweep is the host-side catch-up.
        """
        try:
            from open_webui.models.tags import Tags  # type: ignore[import-not-found]
        except Exception:
            return 0
        chat_ids = sorted(known) if known else []
        if not chat_ids:
            return 0
        try:
            tags_by_chat = await Tags.get_tags_by_resources("chat", chat_ids[:1000])
        except Exception:
            return 0
        candidates = [
            chat_id
            for chat_id, tags in (tags_by_chat or {}).items()
            if any(str((tag or {}).get("name") or "").startswith(_KOS_TAG_PREFIXES) for tag in tags)
        ]
        if not candidates:
            return 0
        try:
            sessions = await self._request_json(
                "GET",
                "/v1/bridge/sessions",
                params={"source_client": "open_webui", "limit": 500},
            )
        except Exception:
            return 0
        # A saturated page cannot prove a session is missing, so leave everything alone.
        if not isinstance(sessions, list) or len(sessions) >= 500:
            return 0
        mounted = {str(s.get("external_session_id") or "") for s in sessions}
        cleaned = 0
        for chat_id in candidates:
            if chat_id in mounted:
                continue
            summary = await _revoke_kos_projection(chat_id, user, _revocation_note(0), emitter)
            if summary.get("tags_removed") or summary.get("trail_messages"):
                cleaned += 1
        return cleaned

    async def _self_heal_projection(
        self,
        chat_id: str,
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    ) -> int:
        """Revoke a stale projection on a normal turn (e.g. after a /map deletion)."""
        if not chat_id or chat_id.startswith(_UNLISTED_CHAT_ID_PREFIXES):
            return 0
        return await self._sweep_orphan_projections(user, emitter, {chat_id})

    async def _handle_detach(
        self,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        messages: List[Dict[str, Any]],
        chat_id: str,
        user: Optional[Dict[str, Any]],
    ) -> None:
        """`/attach detach`: revoke this chat mount and undo its Open WebUI projection."""

        async def publish(text: str) -> None:
            if chat_id:
                _remember_deterministic_text(chat_id, f"{text}\n\n{_GC_OVERRIDE_SUFFIX}")
            await self._emit_message(emitter, text)

        deleted = False
        removed = 0
        if chat_id:
            result = await self._request_json(
                "DELETE",
                "/v1/bridge/sessions/by-external",
                params={
                    "source_client": "open_webui",
                    "external_session_id": chat_id,
                    "reclaim_activation": "true",
                },
            )
            deleted = bool(result.get("deleted"))
            removed = int(result.get("mappings_removed") or 0)

        projection = await _revoke_kos_projection(
            chat_id, user, _revocation_note(removed), emitter
        )
        tags = len(projection.get("tags_removed") or [])
        trail = int(projection.get("trail_messages") or 0)
        if deleted:
            headline = f"**已撤销该会话的 KOS 挂载**：DB III 记录已删除，回收 {removed} 条映射。"
        else:
            headline = "**该会话在 DB III 中没有挂载记录**，本次只清理投影残留。"
        detail = f"清理 {tags} 个 KOS 原生标签、{trail} 条消息的状态轨迹"
        if projection.get("title_unbadged"):
            detail += "，并去掉标题上的 `✦ ` 徽章"
        detail += "。"
        body_text = headline + detail
        messages.insert(
            0,
            {
                "role": "system",
                "content": f"[Human KOS /attach detach] {body_text}\n\n{_GC_AUTHORITY_NOTE}",
            },
        )
        await publish(f"**Human KOS 插件输出（非模型生成）**\n\n{body_text}")
        await self._emit_status(
            emitter, f"已撤销挂载：{tags} 个标签、{trail} 条轨迹", done=True
        )

    async def _handle_gc(
        self,
        args: str,
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        messages: List[Dict[str, Any]],
        chat_id: str = "",
        user: Optional[Dict[str, Any]] = None,
    ) -> None:
        async def publish(text: str) -> None:
            if chat_id:
                _remember_deterministic_text(chat_id, f"{text}\n\n{_GC_OVERRIDE_SUFFIX}")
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
            pending = await self._request_json(
                "GET",
                "/v1/bridge/sessions/dangling",
                params={"source_client": "open_webui", "limit": 500},
            )
            result = await self._post_json(
                "/v1/bridge/sessions/purge",
                {"source_client": "open_webui", "reclaim_activation": True},
            )
            projections = await self._revoke_projection_for_rows(pending or [], user, emitter)
            projection_note = f"，并撤销 {projections} 条会话的标签与轨迹" if projections else ""
            messages.insert(
                0,
                {
                    "role": "system",
                    "content": (
                        f"[Human KOS /attach gc] 已清理 {result.get('purged', 0)} 条 dangling 会话，"
                        f"回收 {result.get('mappings_removed', 0)} 条锚点{projection_note}。\n\n"
                        + _GC_AUTHORITY_NOTE
                    ),
                },
            )
            await publish(
                "**Human KOS 插件输出（非模型生成）**\n\n"
                f"**已清理 {result.get('purged', 0)} 条 dangling 会话**，回收 "
                f"{result.get('mappings_removed', 0)} 条锚点、{result.get('activation_reclaimed', 0)} 个独占激活"
                + projection_note
                + "。"
            )
            await self._emit_status(emitter, f"已清理 {result.get('purged', 0)} 条待清理会话", done=True)
            return

        removed = 0
        mappings_removed = 0
        deleted_rows: List[Dict[str, Any]] = []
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
            if res.get("deleted"):
                deleted_rows.append(res)
        projections = await self._revoke_projection_for_rows(deleted_rows, user, emitter)
        projection_note = f"，并撤销 {projections} 条会话的标签与轨迹" if projections else ""
        messages.insert(
            0,
            {
                "role": "system",
                "content": (
                    f"[Human KOS /attach gc] 已删除 {removed} 条会话，回收 {mappings_removed} 条锚点{projection_note}。\n\n"
                    + _GC_AUTHORITY_NOTE
                ),
            },
        )
        await publish(
            "**Human KOS 插件输出（非模型生成）**\n\n"
            f"**已删除 {removed} 条会话**，回收 {mappings_removed} 条锚点" + projection_note + "。"
        )
        await self._emit_status(emitter, f"已删除 {removed} 条会话", done=True)

    async def _handle_gc_scan(
        self,
        user: Optional[Dict[str, Any]],
        emitter: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        messages: List[Dict[str, Any]],
        publish: Callable[[str], Awaitable[None]],
    ) -> None:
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

        ttl = await self._expire_unlisted_sessions()
        expired = [str(uid) for uid in (ttl.get("expired") or [])]
        renewed = [str(uid) for uid in (ttl.get("renewed") or [])]

        # Deletions done outside Open WebUI (e.g. the /map workbench) leave KOS tags and
        # status trails behind; the same projection check sweeps them up here.
        projections = await self._sweep_orphan_projections(user, emitter, known)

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
        if projections:
            lines.append(
                f"- 清理残留投影：{projections} 条会话（DB III 已无记录，KOS 标签与轨迹已撤销）"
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

    async def _known_chat_ids(self, user: Optional[Dict[str, Any]]) -> Optional[set]:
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
        try:
            rows = await self._request_json(
                "GET",
                "/v1/bridge/sessions",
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
        __request__: Any = None,
        __model__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return body

        user_text = _extract_last_user_text(messages)
        if not user_text:
            return body

        metadata = _body_metadata(body)
        chat_id = str(body.get("chat_id") or metadata.get("chat_id") or "")
        user_message_id = _user_message_id(body)
        generation = _reply_generation(body)

        # 0. Regenerated /attach* command turn: reuse the prior result instead of replaying
        # the DB III / tag / detach / gc side effects (BUG-19).
        if _is_side_effecting_command(user_text):
            reused = await self._maybe_reuse_command_result(
                body,
                chat_id,
                user_message_id,
                user_text,
                generation,
                __event_emitter__,
            )
            if reused is not None:
                return reused

        # 1. Manual confirmation commit: /attach confirm FACET:node_id ...
        m_confirm = _ATTACH_CONFIRM_RE.match(user_text)
        if m_confirm:
            bindings = _parse_confirm_bindings(m_confirm.group(1))
            if not bindings:
                await self._emit_status(__event_emitter__, "未解析到有效的 FACET:node_id 绑定项", done=True)
                return body
            chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "owui-session")
            session_payload, _ = self._build_session_and_query(body, messages)
            await _apply_host_chat_title(session_payload, chat_id)
            await self._emit_status(__event_emitter__, "正在校验 L1 节点并写入 DB III…", done=False)
            result = await self._post_json(
                "/v1/bridge/attach/confirm",
                {
                    "session": session_payload,
                    "bindings": bindings,
                },
            )
            applied = result.get("applied_bindings", [])
            projection_bindings = (result.get("session") or {}).get("mappings") or applied
            projection = await _project_kos_to_open_webui(
                chat_id,
                projection_bindings,
                __user__,
                __event_emitter__,
                sync_tags=self.valves.sync_owui_tags,
                mark_title_badge=self.valves.mark_attached_badge_in_title,
            )
            synced_count = len(projection.get("tags_synced") or [])
            tag_suffix = f"（已同步 {synced_count} 个原生标签）" if synced_count else ""
            summary_note = (
                f"[Human KOS DB III 挂载成功] session_uid={result['session']['session_uid']}, "
                f"已绑定 {len(applied)} 个五维锚点{tag_suffix}："
                + ", ".join(f"{b['facet_type']}:{b['node_id']}({b['canonical_label']})" for b in applied)
            )
            messages.insert(0, {"role": "system", "content": summary_note})
            map_url = f"{(self.valves.public_map_base or self.valves.kos_api_url).rstrip('/')}/map"
            collapsible = (
                f"<details>\n<summary>Human KOS 手工挂载成功（{len(applied)} 锚点{tag_suffix}）</summary>\n\n"
                f"- 会话记录：`{result['session']['session_uid']}`（`binding_source=user_attach`）\n"
                f"- 2D 知识世界地图：<{map_url}>\n\n"
                + "\n".join(
                    f"- **[{b['facet_type']}]** `{b['node_id']}` **{b['canonical_label']}** — {b.get('breadcrumb_path', '')}"
                    for b in applied
                )
                + "\n</details>"
            )
            _remember_deterministic_text(chat_id, collapsible)
            await self._record_command_receipt(chat_id, user_message_id, user_text)
            await self._emit_status(__event_emitter__, f"已挂载 {len(applied)} 个五维锚点至 DB III{tag_suffix}", done=True)
            _strip_model_tools(body)
            return body

        # 1.5 Manual revocation: /attach detach [说明]
        m_detach = _ATTACH_DETACH_RE.match(user_text)
        if m_detach:
            chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "")
            await self._handle_detach(__event_emitter__, messages, chat_id, __user__)
            await self._record_command_receipt(chat_id, user_message_id, user_text)
            _strip_model_tools(body)
            return body

        # 2. Deterministic garbage collection: /attach gc [scan | confirm ...]
        m_gc = _ATTACH_GC_RE.match(user_text)
        if m_gc:
            chat_id = str(body.get("chat_id") or body.get("metadata", {}).get("chat_id") or "")
            await self._handle_gc(m_gc.group(1) or "", __event_emitter__, messages, chat_id, __user__)
            await self._record_command_receipt(chat_id, user_message_id, user_text)
            _strip_model_tools(body)
            return body

        # 3. Backup manual proposal flow: /attach-manual [query] or /attach manual [query]
        m_manual = _ATTACH_MANUAL_RE.match(user_text)
        if m_manual:
            query_text = (m_manual.group(1) or "").strip()
            if not query_text:
                _, query_text = self._build_session_and_query(body, messages)
            if not query_text:
                return body
            await self._emit_status(__event_emitter__, "正在检索 Human KOS 五维正交分面候选（手工模式）…", done=False)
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
            await self._emit_status(__event_emitter__, "已注入五维隔离候选池（手工模式，等待 /attach confirm）", done=True)
            return body

        # 4. Default zero-friction autonomous attach: /attach [optional focus hint]
        m_auto = _ATTACH_AUTO_RE.match(user_text)
        if m_auto:
            result = await self._handle_auto_attach(
                focus_hint=(m_auto.group(1) or "").strip(),
                body=body,
                messages=messages,
                user=__user__,
                emitter=__event_emitter__,
                request=__request__,
                model=__model__,
            )
            await self._record_command_receipt(chat_id, user_message_id, user_text)
            return result

        # 5. Normal conversation turn: strip historical KOS command pairs so KOS ops stay session-unrelated.
        # A mount deleted outside Open WebUI (e.g. the /map workbench) leaves its tags and
        # status trail behind; the next turn in that chat revokes the stale projection.
        try:
            await self._self_heal_projection(chat_id, __user__, __event_emitter__)
        except Exception:
            pass
        if self.valves.strip_kos_history:
            stripped = strip_kos_command_turns(messages)
            if stripped:
                body["messages"] = stripped
                messages = stripped

        # Open WebUI does not copy per-message statusHistory, so a new assistant message
        # on a mounted session would otherwise look unmounted (BUG-20). Regenerate adds an
        # assistant sibling to the same user message; edit + Send adds a new user-message
        # sibling, where the reply ordinal is still 1. Show the session-level mount summary
        # for both without re-running the mount.
        mount_reason = ""
        if generation is not None and generation > 1:
            mount_reason = "重新生成继承"
        elif user_message_id:
            user_message = metadata.get("user_message")
            if await _user_message_has_siblings(
                chat_id,
                user_message_id,
                user_message if isinstance(user_message, dict) else None,
            ):
                mount_reason = "编辑后继承"
        if mount_reason:
            await self._emit_inherited_mount_status(chat_id, __event_emitter__, mount_reason)

        if self.valves.auto_premount:
            proposal = await self._post_json(
                "/v1/bridge/attach/propose",
                {
                    "query_text": user_text,
                    "mode": self.valves.retrieval_mode,
                    "top_k_per_facet": self.valves.top_k_per_facet,
                },
            )
            map_url = f"{(self.valves.public_map_base or self.valves.kos_api_url).rstrip('/')}/map"
            context_block = _format_proposal_context(proposal, map_url)
            messages.insert(0, {"role": "system", "content": context_block})
            await self._emit_status(__event_emitter__, "已静默预挂载五维候选上下文", done=True)

        return body

    async def outlet(
        self,
        body: Dict[str, Any],
        __user__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        """Make the assistant bubble deterministic on autonomous /attach, /attach confirm, and /attach gc turns."""
        messages = body.get("messages")
        chat_id = str(body.get("chat_id") or "")
        if not chat_id or not isinstance(messages, list) or not messages:
            return body

        text = _take_deterministic_text(chat_id)
        if not text:
            return body

        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                msg["content"] = text
                msg.pop("tool_calls", None)
                if isinstance(msg.get("output"), list) and msg["output"]:
                    tail = msg["output"][-1]
                    msg["output"] = [
                        {
                            "type": "message",
                            "id": (tail.get("id") if isinstance(tail, dict) else None) or "msg_kos_cmd",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    ]
                break
        return body
