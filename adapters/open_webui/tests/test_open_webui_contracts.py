"""Offline contract verification tests for the Open WebUI v0.13.4–v0.14.3 zero-fork thin adapter kit (P3-A7).

Validates directly against Open WebUI v0.13.4 specifications (re-checked against
v0.13.5 on 2026-12-07, v0.14.0 on 2026-12-09 and v0.14.3 on 2026-12-21) inspected in
`Client Reference/Open WebUI/repo/backend/open_webui/utils/mcp/apps.py`,
`functions.py`, and `routers/automations.py` without modifying Open WebUI source.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from dateutil.rrule import rrulestr

from kos_engine.api.http_app import create_app
from kos_engine.api.mcp_server import (
    MCP_APP_MAX_BYTES,
    MCP_APP_MIME_TYPE,
    MCP_APP_RESOURCE_URI,
    build_mcp_app_ui_meta,
    load_mcp_app_html,
)
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.core.workspace import KosWorkspace

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
ADAPTER_DIR = REPO_ROOT / "adapters" / "open_webui"
L1_CORE = Path(
    os.environ.get("KOS_CORE_DB")
    or next(
        (
            str(b / r)
            for b in (REPO_ROOT, REPO_ROOT.parent)
            for r in ("kos_build/release/human_kos_core.sqlite", "data/human_kos_core.sqlite")
            if (b / r).is_file()
        ),
        str(REPO_ROOT / "data" / "human_kos_core.sqlite"),
    )
)
L1_EXT_DIR = Path(os.environ.get("KOS_EXT_DIR") or (L1_CORE.parent / "human_kos_ext"))

# Exact domain regex copied from Open WebUI v0.13.4 backend/open_webui/utils/mcp/apps.py
# (that file is byte-identical in v0.13.5, v0.14.0 and v0.14.3, verified 2026-12-21)
_OWUI_APP_CSP_DOMAIN_RE = re.compile(
    r"(?:https?|wss?)://(?:\*\.)?(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]{1,5})?"
)


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mcp_app_bundle_matches_open_webui_v0134_apps_py() -> None:
    """Verify built 2D map HTML meets Open WebUI 5 MB limit, ui:// URI, MIME, and app_csp."""
    meta = build_mcp_app_ui_meta("http://127.0.0.1:8787")
    ui = meta["ui"]
    assert ui["resourceUri"] == MCP_APP_RESOURCE_URI
    assert ui["resourceUri"].startswith("ui://")

    for key, values in ui["csp"].items():
        assert isinstance(values, list)
        for v in values:
            assert _OWUI_APP_CSP_DOMAIN_RE.fullmatch(v), f"Invalid CSP domain in {key}: {v}"
            if key != "connectDomains":
                assert v.startswith(("http://", "https://"))

    html = load_mcp_app_html(api_origin="http://127.0.0.1:8787")
    size_bytes = len(html.encode("utf-8"))
    assert 10_000 < size_bytes < MCP_APP_MAX_BYTES, f"Unexpected bundle size: {size_bytes}"
    # Must contain zero external CDN script/link tags (would violate default-src 'none')
    assert not re.search(r'<script[^>]+src=["\']https?://', html, re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html, re.IGNORECASE)
    assert MCP_APP_MIME_TYPE == "text/html;profile=mcp-app"


def test_rrule_automation_and_mcp_config_valid() -> None:
    auto_path = ADAPTER_DIR / "automations" / "serendipity_rrule.json"
    auto = json.loads(auto_path.read_text(encoding="utf-8"))
    rule = rrulestr(auto["rrule"], dtstart=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc))
    upcoming = [rule.after(datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc))]
    assert upcoming[0] is not None
    assert "kos_generate_serendipity_briefing" in auto["prompt"]

    mcp_cfg = json.loads((ADAPTER_DIR / "mcp" / "mcp_server_config.json").read_text(encoding="utf-8"))
    assert len(mcp_cfg["servers"]) >= 2
    assert mcp_cfg["servers"][0]["mcp_apps"]["mime_type"] == MCP_APP_MIME_TYPE


@pytest.mark.asyncio
async def test_open_webui_filter_and_action_end_to_end(tmp_path: Path) -> None:
    """Exercise Open WebUI Filter (/attach propose + confirm) and Action against live FastAPI ASGI app."""
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter")
            action_mod = _load_module(ADAPTER_DIR / "functions" / "kos_explore_action.py", "kos_explore_action")

            filt = filter_mod.Filter(http_client=client)
            events = []

            async def emitter(ev):
                events.append(ev)

            # 1. /attach-manual propose injects strictly isolated 5-facet candidates into system message
            body = {
                "chat_id": "owui-e2e-1",
                "metadata": {"title": "图谱与智能体架构"},
                "messages": [{"role": "user", "content": "/attach-manual 大语言模型与知识图谱"}],
            }
            out_body = await filt.inlet(body, __event_emitter__=emitter)
            assert out_body["messages"][0]["role"] == "system"
            sys_ctx = out_body["messages"][0]["content"]
            for facet in ("DOMAIN", "ACTIVITY", "PROCESS", "ARTIFACT", "STANCE"):
                assert f"### {facet}" in sys_ctx

            # 2. /attach confirm writes verified L1 node into DB III
            proc_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            confirm_body = {
                "chat_id": "owui-e2e-1",
                "metadata": {"title": "图谱与智能体架构"},
                "tool_ids": ["server:mcp:human-kos-engine"],
                "tools": [{"type": "function", "function": {"name": "kos_get_meta"}}],
                "messages": [
                    {"role": "user", "content": f"/attach confirm PROCESS:{proc_node.node_id}"},
                ],
            }
            out_confirm = await filt.inlet(confirm_body, __event_emitter__=emitter)
            assert "Human KOS DB III 挂载成功" in out_confirm["messages"][0]["content"]
            assert bridge.get_stats()["mappings"] == 1
            # BUG-09: the mount is already persisted, so the confirm turn runs tool-free --
            # a model that keeps its tools can reach a write path on a turn that is
            # supposed to be over.
            assert out_confirm["tool_ids"] == []
            assert out_confirm["tools"] == []

            # 3. Action function performs 2-hop traversal and emits exploration card
            act = action_mod.Action(http_client=client)
            act_res = await act.action(
                {"messages": [{"role": "user", "content": "knowledge graph machine learning reasoning"}]},
                __event_emitter__=emitter,
            )
            assert act_res["status"] == "ok"
            assert act_res["node_count"] >= 1
            assert "Human KOS 沿边拓扑探索摘要" in act_res["markdown"]
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_chat_delete_event_then_attach_gc(tmp_path: Path) -> None:
    """Event Function (chat.deleted) + deterministic /attach gc against the live ASGI app.

    Mirrors Open WebUI `events.py::dispatch_event_functions()` (the handler receives the
    event dict plus `__event_name__`; byte-identical in v0.13.4–v0.14.0) and the
    `chat.deleted` publish site in `routers/chats.py` (published after commit).
    """
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_gc")
            event_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_chat_delete_sync.py", "kos_chat_delete_sync"
            )

            events = []

            async def emitter(ev):
                events.append(ev)

            filt = filter_mod.Filter(http_client=client)
            proc_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            chat_id = "owui-evt-1"
            await filt.inlet(
                {
                    "chat_id": chat_id,
                    "metadata": {"title": "事件同步会话"},
                    "messages": [{"role": "user", "content": f"/attach confirm PROCESS:{proc_node.node_id}"}],
                },
                __event_emitter__=emitter,
            )
            assert bridge.get_stats()["sessions"] == 1
            assert bridge.get_stats()["mappings"] == 1

            # 1. Open WebUI publishes chat.deleted -> session becomes dangling, ledger kept
            ev = event_mod.Event(http_client=client)
            await ev.event(
                event={"event": "chat.deleted", "subject": {"type": "chat", "id": chat_id}},
                __event_name__="chat.deleted",
            )
            dangling = bridge.list_dangling_sessions()
            assert len(dangling) == 1
            assert dangling[0].external_session_id == chat_id
            assert dangling[0].dangling_at is not None
            assert bridge.get_stats()["sessions"] == 1

            # 2. /attach gc only lists; nothing is deleted before explicit confirmation
            out_list = await filt.inlet(
                {
                    "chat_id": chat_id,
                    "tool_ids": ["server:mcp:human-kos-engine"],
                    "tools": [{"type": "function", "function": {"name": "kos_get_meta"}}],
                    "messages": [{"role": "user", "content": "/attach gc"}],
                },
                __event_emitter__=emitter,
            )
            assert "待清理清单" in out_list["messages"][0]["content"]
            # Deterministic turn: the model gets no tool surface to "verify" against.
            assert out_list["tool_ids"] == []
            assert out_list["tools"] == []
            assert bridge.get_stats()["sessions"] == 1

            # 3. /attach gc confirm all purges the dangling session and its mappings
            out_confirm = await filt.inlet(
                {"chat_id": chat_id, "messages": [{"role": "user", "content": "/attach gc confirm all"}]},
                __event_emitter__=emitter,
            )
            assert "已清理" in out_confirm["messages"][0]["content"]
            assert bridge.get_stats()["sessions"] == 0
            assert bridge.get_stats()["mappings"] == 0

            # 4. outlet rebuilds the visible bubble: 0.13.x renders `output`, not `content`
            outlet_body = {
                "chat_id": chat_id,
                "messages": [
                    {"id": "u1", "role": "user", "content": "/attach gc confirm all"},
                    {
                        "id": "a1",
                        "role": "assistant",
                        "content": "\n\n**Human KOS 插件输出（非模型生成）**\n\n已清理 1 条 dangling 会话，回收 1 条锚点。",
                        "output": [
                            {
                                "type": "message",
                                "id": "msg_1",
                                "status": "completed",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "我无法确认清理已执行，bridge_stats 没有变化。",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
            out = await filt.outlet(outlet_body, __event_emitter__=emitter)
            assistant = out["messages"][-1]
            assert "已清理" in assistant["content"]
            assert "无法确认" not in assistant["content"]
            assert len(assistant["output"]) == 1
            assert "无法确认" not in assistant["output"][0]["content"][0]["text"]
            assert "已清理" in assistant["output"][0]["content"][0]["text"]
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_chat_delete_sync_purge_policy_and_deleted_all(tmp_path: Path) -> None:
    """Valve `purge` deletes immediately; `chat.all_deleted` bulk-purges one client only."""
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_purge")
            event_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_chat_delete_sync.py", "kos_chat_delete_sync_purge"
            )
            filt = filter_mod.Filter(http_client=client)
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]

            for chat in ("owui-p1", "owui-p2", "cherry-p1"):
                client_name = "open_webui" if chat.startswith("owui") else "cherry_studio"
                await client.post(
                    "/v1/bridge/attach/confirm",
                    json={
                        "session": {
                            "source_client": client_name,
                            "external_session_id": chat,
                            "title": f"会话 {chat}",
                            "content_text": f"正文 {chat}",
                        },
                        "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id, "confidence": 0.9}],
                    },
                )
            assert bridge.get_stats()["sessions"] == 3
            del filt

            ev = event_mod.Event(http_client=client)
            ev.valves = ev.Valves(on_chat_deleted="purge")

            # 3a. purge policy deletes the matching DB III row immediately
            await ev.event(
                event={"event": "chat.deleted", "subject": {"type": "chat", "id": "owui-p1"}},
                __event_name__="chat.deleted",
            )
            remaining = {s.external_session_id for s in bridge.list_sessions()}
            assert remaining == {"owui-p2", "cherry-p1"}

            # 3b. Open WebUI dispatches the canonical chat.all_deleted name (user subject,
            # no chat ids). The default bulk policy is mark_dangling: no-op, nothing is lost.
            await ev.event(
                event={"event": "chat.all_deleted", "subject": {"type": "user", "id": "user-1"}},
                __event_name__="chat.all_deleted",
            )
            assert bridge.get_stats()["sessions"] == 2

            # 3c. the legacy alias still works for callers built against the old
            # LEGACY_EVENT_NAMES spelling. Historically this was the only tested name,
            # which masked the fact that Open WebUI never sends it as __event_name__.
            await ev.event(event={"event": "chat.deleted_all"}, __event_name__="chat.deleted_all")
            assert bridge.get_stats()["sessions"] == 2

            # 3d. explicit bulk purge via the canonical event only touches this client
            ev.valves = ev.Valves(on_chat_deleted_all="purge")
            await ev.event(
                event={"event": "chat.all_deleted", "subject": {"type": "user", "id": "user-1"}},
                __event_name__="chat.all_deleted",
            )
            remaining = {s.external_session_id for s in bridge.list_sessions()}
            assert remaining == {"cherry-p1"}
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_attach_gc_scan_marks_lost_events_without_deleting(tmp_path: Path) -> None:
    """`/attach gc scan` repairs events that were dropped while kos-engine was down.

    The scan only marks: sessions whose chat disappeared are flagged dangling, the
    ledger keeps its rows, and deletion still requires `/attach gc confirm`.
    A failed chat-list read must not be mistaken for "every chat is gone".
    """
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_scan")
            filt = filter_mod.Filter(http_client=client)
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]

            for chat in ("keep-1", "gone-1"):
                await client.post(
                    "/v1/bridge/attach/confirm",
                    json={
                        "session": {
                            "source_client": "open_webui",
                            "external_session_id": chat,
                            "title": f"会话 {chat}",
                            "content_text": f"正文 {chat}",
                        },
                        "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                    },
                )
            assert bridge.get_stats()["sessions"] == 2

            events = []

            async def emitter(ev):
                events.append(ev)

            async def known_only_keep(user):
                return {"keep-1"}

            filt._known_chat_ids = known_only_keep
            out = await filt.inlet(
                {"chat_id": "owui-scan-1", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            report = out["messages"][0]["content"]
            assert "对账" in report
            assert "新增标记：1" in report
            # marked, not deleted: the ledger keeps both rows
            assert {s.external_session_id for s in bridge.list_sessions()} == {"keep-1", "gone-1"}
            dangling = bridge.list_dangling_sessions()
            assert [s.external_session_id for s in dangling] == ["gone-1"]

            # a failed read must not be read as "all chats are gone"
            async def unreadable(user):
                return None

            filt._known_chat_ids = unreadable
            out2 = await filt.inlet(
                {"chat_id": "owui-scan-2", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert "无法读取" in out2["messages"][0]["content"]
            assert len(bridge.list_dangling_sessions()) == 1
            assert bridge.get_stats()["sessions"] == 2
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_attach_gc_scan_ages_out_unlisted_sessions(tmp_path: Path) -> None:
    """IMPR-14: the rows the scan has to spare get a TTL, and expiry still only marks.

    A `temporary:`/`local:` session is never in the chat list, so BUG-10's fix keeps it
    out of the diff for good. The same scan now asks the engine to expire the ones that
    went unused past the Valve TTL; the marked rows then flow through the ordinary
    `/attach gc` review and `confirm` path, so no data disappears without a human step.
    """
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_ttl"
            )
            filt = filter_mod.Filter(http_client=client)
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]

            stale_id = "temporary:session-a:33333333-3333-3333-3333-333333333333"
            fresh_id = "local:session-b"
            for chat in ("keep-1", stale_id, fresh_id):
                await client.post(
                    "/v1/bridge/attach/confirm",
                    json={
                        "session": {
                            "source_client": "open_webui",
                            "external_session_id": chat,
                            "title": f"会话 {chat}",
                            "content_text": f"正文 {chat}",
                        },
                        "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                    },
                )
            stale_uid = next(
                s.session_uid for s in bridge.list_sessions() if s.external_session_id == stale_id
            )
            bridge._con.execute(
                "UPDATE bridge_sessions SET updated_at = ? WHERE session_uid = ?",
                ("2020-01-01T00:00:00Z", stale_uid),
            )
            bridge._con.commit()

            events = []

            async def emitter(ev):
                events.append(ev)

            async def only_listed(user):
                return {"keep-1"}

            filt._known_chat_ids = only_listed
            assert filt.valves.unlisted_session_ttl_days == 30
            out = await filt.inlet(
                {"chat_id": "owui-scan-ttl", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            report = out["messages"][0]["content"]
            assert "临时会话 TTL" in report
            assert "本次新增标记 1 条" in report
            # Marked, not deleted: the ledger keeps every row until a human confirms.
            assert bridge.get_stats()["sessions"] == 3
            assert [s.external_session_id for s in bridge.list_dangling_sessions()] == [stale_id]
            fresh = next(s for s in bridge.list_sessions() if s.external_session_id == fresh_id)
            assert fresh.dangling_at is None

            # An /attach in that chat proves it is alive, so the next scan withdraws the
            # mark instead of relabelling it as "the source chat was deleted".
            await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": stale_id,
                        "title": f"会话 {stale_id}",
                        "content_text": "临时会话里又问了一句，内容已变",
                        "turn_count": 3,
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                },
            )
            out_renew = await filt.inlet(
                {"chat_id": "owui-scan-ttl-renew", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            renewed_report = out_renew["messages"][0]["content"]
            assert "已撤回标记" in renewed_report
            assert "已标记为「源会话已删除」" not in renewed_report
            assert bridge.list_dangling_sessions() == []
            assert bridge.get_stats()["sessions"] == 3

            # Stale again: the same row expires and is marked a second time.
            bridge._con.execute(
                "UPDATE bridge_sessions SET updated_at = ? WHERE session_uid = ?",
                ("2020-01-01T00:00:00Z", stale_uid),
            )
            bridge._con.commit()
            out_again = await filt.inlet(
                {"chat_id": "owui-scan-ttl-again", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert "本次新增标记 1 条" in out_again["messages"][0]["content"]

            # Valve 0 turns the pass off: the existing mark is left exactly as it was.
            filt.valves.unlisted_session_ttl_days = 0
            out_off = await filt.inlet(
                {"chat_id": "owui-scan-ttl-off", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert "已在 Valve `unlisted_session_ttl_days` 中关闭" in out_off["messages"][0]["content"]
            assert [s.external_session_id for s in bridge.list_dangling_sessions()] == [stale_id]

            # The marked row is already cleanable through the unchanged confirm path.
            out2 = await filt.inlet(
                {
                    "chat_id": "owui-scan-ttl-confirm",
                    "messages": [{"role": "user", "content": f"/attach gc confirm {stale_uid}"}],
                },
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert "已删除 1 条会话" in out2["messages"][0]["content"]
            assert bridge.get_session(stale_uid) is None
            assert {s.external_session_id for s in bridge.list_sessions()} == {"keep-1", fresh_id}
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_attach_gc_scan_spares_incognito_sessions(tmp_path: Path) -> None:
    """An incognito chat is alive but unlistable, so the scan must not condemn it.

    Open WebUI keeps temporary chats under `temporary:` (v0.13.5+) and used `local:`
    before that; `Chats.get_chat_list_by_user_id()` never returns them, so a diff on
    that list alone marked every `/attach` done in such a chat as a lost session
    (BUG-10). The scan unions DB III's unlistable ids into the live side instead.
    """
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_incognito"
            )
            filt = filter_mod.Filter(http_client=client)
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]

            incognito = (
                "temporary:session-a:11111111-1111-1111-1111-111111111111",
                "local:session-b",
            )
            for chat in ("keep-1", "gone-1", *incognito):
                await client.post(
                    "/v1/bridge/attach/confirm",
                    json={
                        "session": {
                            "source_client": "open_webui",
                            "external_session_id": chat,
                            "title": f"会话 {chat}",
                            "content_text": f"正文 {chat}",
                        },
                        "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                    },
                )
            assert bridge.get_stats()["sessions"] == 4

            events = []

            async def emitter(ev):
                events.append(ev)

            async def only_listed(user):
                return {"keep-1"}

            filt._known_chat_ids = only_listed
            out = await filt.inlet(
                {"chat_id": "owui-scan-3", "messages": [{"role": "user", "content": "/attach gc scan"}]},
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            report = out["messages"][0]["content"]
            # only the chat that really disappeared is marked
            assert "新增标记：1" in report
            assert [s.external_session_id for s in bridge.list_dangling_sessions()] == ["gone-1"]
            assert {s.external_session_id for s in bridge.list_sessions()} == {
                "keep-1",
                "gone-1",
                *incognito,
            }
            assert "另有 2 条临时会话" in report
    finally:
        bridge.close()
        ws.close()

@pytest.mark.asyncio
async def test_auto_attach_action_zero_bubble_and_status_history(tmp_path: Path) -> None:
    """FEAT-19: Action runs session-unrelated autonomous attach with StatusHistory + toast and zero message edits."""
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            action_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action"
            )
            stance_node = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False).sections[0].roots[0].node_id
            step_counter = {"n": 0}

            async def fake_host_llm(messages, tools):
                step_counter["n"] += 1
                if step_counter["n"] == 1:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_sub",
                                "type": "function",
                                "function": {
                                    "name": "kos_search_subtree",
                                    "arguments": json.dumps(
                                        {"root_node_id": "ccs:ROOT", "query_text": "machine learning", "max_depth": 4}
                                    ),
                                },
                            }
                        ],
                    }
                sub = json.loads(messages[-1]["content"])
                proc_node = sub["matches"][0]["node_id"]
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_commit",
                            "type": "function",
                            "function": {
                                "name": "kos_commit_attach",
                                "arguments": json.dumps(
                                    {
                                        "bindings": [
                                            {
                                                "facet_type": "PROCESS",
                                                "node_id": proc_node,
                                                "confidence": 0.94,
                                                "reason": "子树检索定位到机器学习过程，breadcrumb 与对话主题一致",
                                            },
                                            {
                                                "facet_type": "STANCE",
                                                "node_id": stance_node,
                                                "confidence": 0.89,
                                                "reason": "对话以协作推理展开，匹配该认知姿态",
                                            },
                                        ],
                                        "rationale": "通过子树检索定位机器学习并绑定认知姿态",
                                    }
                                ),
                            },
                        }
                    ],
                }

            act = action_mod.Action(http_client=client, llm_caller=fake_host_llm)
            act.valves.retrieval_mode = "bm25"
            events = []

            async def emitter(ev):
                events.append(ev)

            res = await act.action(
                {
                    "chat_id": "owui-action-auto-1",
                    "metadata": {"title": "机器学习与知识图谱"},
                    "messages": [
                        {"role": "user", "content": "我们来讨论机器学习中的图谱推理方法。"},
                        {"role": "assistant", "content": "好的，可以从符号推理与神经网络结合切入。"},
                    ],
                },
                __event_emitter__=emitter,
            )
            assert res["status"] == "committed"
            assert res["applied_count"] == 2
            assert all(b["binding_source"] == "auto_attach" for b in res["applied_bindings"])
            assert bridge.get_stats()["sessions"] == 1
            assert bridge.get_stats()["mappings"] == 2

            # Zero chat-bubble mutations (no message/replace events); compact StatusHistory + toast only.
            ev_types = [e["type"] for e in events]
            assert "message" not in ev_types
            assert "replace" not in ev_types
            assert "status" in ev_types
            assert "notification" in ev_types
            final_status = [e for e in events if e["type"] == "status"][-1]
            assert final_status["data"]["done"] is True
            assert "已自动挂载至 Human KOS" in final_status["data"]["description"]
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_filter_autonomous_attach_b1_collapsible_and_history_stripping(tmp_path: Path) -> None:
    """FEAT-19: /attach runs autonomous mount -> B1 <details> outlet, and later turns strip KOS history."""
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            filter_mod = _load_module(ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_auto")
            proc_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            stance_node = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False).sections[0].roots[0].node_id

            calls = {"n": 0}

            async def fake_host_llm(messages, tools):
                calls["n"] += 1
                # Phase 1 must be analysis/drill-down; a direct step-1 commit is rejected
                # by the engine (BUG-15), so the fake model verifies before committing.
                if calls["n"] == 1:
                    return {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_search_filter",
                                "type": "function",
                                "function": {
                                    "name": "kos_search_facet",
                                    "arguments": json.dumps(
                                        {"query_text": "大语言模型上下文管理", "facet": "PROCESS", "mode": "bm25", "top_k": 3}
                                    ),
                                },
                            }
                        ],
                    }
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_commit_filter",
                            "type": "function",
                            "function": {
                                "name": "kos_commit_attach",
                                "arguments": json.dumps(
                                    {
                                        "bindings": [
                                            {
                                                "facet_type": "PROCESS",
                                                "node_id": proc_node.node_id,
                                                "confidence": 0.92,
                                                "reason": "单分面检索核验了 LLM 上下文管理过程，breadcrumb 与对话一致",
                                            },
                                            {
                                                "facet_type": "STANCE",
                                                "node_id": stance_node,
                                                "confidence": 0.88,
                                                "reason": "对话为解释性讨论，匹配该认知姿态",
                                            },
                                        ],
                                        "rationale": "核验后自主挂载 LLM 讨论锚点",
                                    }
                                ),
                            },
                        }
                    ],
                }

            filt = filter_mod.Filter(http_client=client, llm_caller=fake_host_llm)
            filt.valves.retrieval_mode = "bm25"
            events = []

            async def emitter(ev):
                events.append(ev)

            chat_id = "owui-filter-auto-1"
            body = {
                "chat_id": chat_id,
                "metadata": {"title": "LLM 架构讨论"},
                "tool_ids": ["server:mcp:human-kos-engine"],
                "tools": [{"type": "function", "function": {"name": "kos_get_meta"}}],
                "messages": [
                    {"role": "user", "content": "请解释大语言模型的上下文管理机制。"},
                    {"role": "assistant", "content": "上下文管理包含窗口裁剪、摘要压缩与外部检索。"},
                    {"role": "user", "content": "/attach"},
                ],
            }
            out_inlet = await filt.inlet(body, __event_emitter__=emitter)
            assert out_inlet["tool_ids"] == []
            assert out_inlet["tools"] == []
            assert out_inlet["max_tokens"] == 16
            assert bridge.get_stats()["sessions"] == 1
            assert bridge.get_stats()["mappings"] == 2
            sess = bridge.list_sessions(source_client="open_webui")[0]
            assert all(m.binding_source == "auto_attach" for m in sess.mappings)

            # Outlet writes B1 collapsible <details> into both content and structured output
            outlet_body = {
                "chat_id": chat_id,
                "messages": [
                    {"id": "u3", "role": "user", "content": "/attach"},
                    {
                        "id": "a3",
                        "role": "assistant",
                        "content": "已挂载",
                        "output": [
                            {
                                "type": "message",
                                "id": "msg_auto",
                                "status": "completed",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "已挂载"}],
                            }
                        ],
                    },
                ],
            }
            out_outlet = await filt.outlet(outlet_body, __event_emitter__=emitter)
            bubble = out_outlet["messages"][-1]
            assert "<details>" in bubble["content"]
            assert "Human KOS 已自动挂载" in bubble["content"]
            assert "<details>" in bubble["output"][0]["content"][0]["text"]

            # Subsequent normal conversation turn automatically strips ALL prior /attach* pairs
            next_turn = {
                "chat_id": chat_id,
                "messages": [
                    {"role": "user", "content": "请解释大语言模型的上下文管理机制。"},
                    {"role": "assistant", "content": "上下文管理包含窗口裁剪、摘要压缩与外部检索。"},
                    {"role": "user", "content": "/attach"},
                    {"role": "assistant", "content": bubble["content"]},
                    {"role": "user", "content": "/attach gc"},
                    {"role": "assistant", "content": "DB III 当前没有待清理记录"},
                    {"role": "user", "content": "那 KV Cache 复用具体怎么实现？"},
                ],
            }
            out_next = await filt.inlet(next_turn, __event_emitter__=emitter)
            remaining_contents = [m["content"] for m in out_next["messages"]]
            assert len(remaining_contents) == 3
            assert all("/attach" not in c and "Human KOS" not in c and "DB III" not in c for c in remaining_contents)
            assert remaining_contents[-1] == "那 KV Cache 复用具体怎么实现？"
    finally:
        bridge.close()
        ws.close()


class _FakeOwuiTag:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeOwuiHost:
    """In-memory stand-in for open_webui.models.tags.Tags and open_webui.models.chats.Chats."""

    def __init__(self, initial_tags=None, initial_titles=None) -> None:
        self.resource_tags = {k: list(v) for k, v in (initial_tags or {}).items()}
        self.tag_colors = {}
        self.titles = dict(initial_titles or {})

    async def get_tags_by_resource(self, resource_type: str, resource_id: str):
        return [_FakeOwuiTag(n) for n in self.resource_tags.get(resource_id, [])]

    async def set_resource_tags(self, resource_type: str, resource_id: str, names, user_id: str):
        self.resource_tags[resource_id] = list(names)

    async def update_tag_color_by_name_and_user_id(self, name: str, user_id: str, color: str):
        self.tag_colors[(user_id, name)] = color
        return True

    async def update_chat_tags_by_id(self, chat_id: str, tags):
        self.resource_tags[chat_id] = list(tags)

    async def get_chat_title_by_id(self, chat_id: str):
        return self.titles.get(chat_id)

    async def update_chat_title_by_id(self, chat_id: str, title: str):
        self.titles[chat_id] = title
        return {"id": chat_id, "title": title}


@pytest.mark.asyncio
async def test_owui_native_tag_projection_and_title_badge(monkeypatch: pytest.MonkeyPatch) -> None:
    """FEAT-20: 5-facet anchors project to colored Open WebUI native tags, preserving user tags & idempotent title badge."""
    import sys
    import types

    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_proj"
    )
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_proj"
    )

    host = _FakeOwuiHost(
        initial_tags={"chat-1": ["my-manual-tag", "域·旧概念"]},
        initial_titles={"chat-1": "拜占庭史与反事实推演"},
    )
    owui_pkg = types.ModuleType("open_webui")
    models_pkg = types.ModuleType("open_webui.models")
    chats_mod = types.ModuleType("open_webui.models.chats")
    tags_mod = types.ModuleType("open_webui.models.tags")
    chats_mod.Chats = host
    tags_mod.Tags = host
    monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)
    monkeypatch.setitem(sys.modules, "open_webui.models.tags", tags_mod)

    bindings = [
        {"facet_type": "DOMAIN", "node_id": "oa:T1", "canonical_label": "Byzantine History"},
        {"facet_type": "ACTIVITY", "node_id": "ic:1", "canonical_label": "历史与考古"},
        {"facet_type": "PROCESS", "node_id": "ccs:1", "canonical_label": "反事实推演"},
        {"facet_type": "ARTIFACT", "node_id": "aat:1", "canonical_label": "初唐"},
        {"facet_type": "STANCE", "node_id": "aei:1", "canonical_label": "思想实验"},
        # Duplicate label in same facet should be deduplicated
        {"facet_type": "STANCE", "node_id": "aei:2", "canonical_label": "思想实验"},
    ]
    events = []

    async def emitter(ev):
        events.append(ev)

    proj = await action_mod._project_kos_to_open_webui(
        "chat-1",
        bindings,
        {"id": "user-42"},
        emitter,
        sync_tags=True,
        mark_title_badge=True,
    )

    # Preserves user's non-KOS tag, replaces stale KOS tag, normalizes whitespace to '_' for tag: search
    assert host.resource_tags["chat-1"] == [
        "my-manual-tag",
        "域·Byzantine_History",
        "活·历史与考古",
        "法·反事实推演",
        "物·初唐",
        "姿·思想实验",
    ]
    assert host.tag_colors == {
        ("user-42", "域·Byzantine_History"): "blue",
        ("user-42", "活·历史与考古"): "green",
        ("user-42", "法·反事实推演"): "teal",
        ("user-42", "物·初唐"): "amber",
        ("user-42", "姿·思想实验"): "violet",
    }
    assert host.titles["chat-1"] == "✦ 拜占庭史与反事实推演"
    assert proj["title_updated"] is True
    assert [e["type"] for e in events] == ["chat:tags", "chat:title"]

    # Second run is idempotent on title badge (never becomes '✦ ✦ ...')
    events.clear()
    proj2 = await filter_mod._project_kos_to_open_webui(
        "chat-1",
        bindings,
        {"id": "user-42"},
        emitter,
        sync_tags=True,
        mark_title_badge=True,
    )
    assert host.titles["chat-1"] == "✦ 拜占庭史与反事实推演"
    assert proj2["title_updated"] is False
    assert [e["type"] for e in events] == ["chat:tags"]

    # Incognito / temporary chats are safely skipped without touching host tables
    events.clear()
    proj_tmp = await action_mod._project_kos_to_open_webui(
        "temporary:sess:1234",
        bindings,
        {"id": "user-42"},
        emitter,
        sync_tags=True,
        mark_title_badge=True,
    )
    assert proj_tmp["skipped_reason"] == "unlisted_chat"
    assert events == []

    # Disabled valves do nothing
    proj_off = await filter_mod._project_kos_to_open_webui(
        "chat-1",
        bindings,
        {"id": "user-42"},
        emitter,
        sync_tags=False,
        mark_title_badge=False,
    )
    assert proj_off["skipped_reason"] == "disabled"
    assert events == []



@pytest.mark.asyncio
async def test_owui_attach_uses_host_chat_title_not_truncated_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-14: DB III stores the chat title, not the first user message truncated to 60 chars.

    `body["metadata"]["title"]` is absent in real Action/Filter payloads, so the old
    fallback recorded a sliced prompt as the session name. The host `Chats` table is the
    authoritative source; temporary chats and lookup failures keep the old fallback.
    """
    import sys
    import types

    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_title"
    )
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_title"
    )

    host = _FakeOwuiHost(initial_titles={"chat-title-1": "Bangumi 书籍排行分析"})
    owui_pkg = types.ModuleType("open_webui")
    models_pkg = types.ModuleType("open_webui.models")
    chats_mod = types.ModuleType("open_webui.models.chats")
    chats_mod.Chats = host
    monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)

    truncated_prompt = "Bangumi作为华语圈资深动画宅的集散地，其动画排行榜的含金量在全球同类排行榜都可以算得上是前列。那么，在书籍领域，B"

    action_payload = {
        "source_client": "open_webui",
        "external_session_id": "chat-title-1",
        "title": truncated_prompt,
    }
    await action_mod._apply_host_chat_title(action_payload, "chat-title-1")
    assert action_payload["title"] == "Bangumi 书籍排行分析"

    filter_payload = {
        "source_client": "open_webui",
        "external_session_id": "chat-title-1",
        "title": truncated_prompt,
    }
    await filter_mod._apply_host_chat_title(filter_payload, "chat-title-1")
    assert filter_payload["title"] == "Bangumi 书籍排行分析"

    # A chat without a host row (unsaved) or an incognito id keeps the heuristic title.
    fallback = {"title": "回退标题"}
    await action_mod._apply_host_chat_title(fallback, "chat-missing")
    assert fallback["title"] == "回退标题"
    await action_mod._apply_host_chat_title(fallback, "temporary:session-a:1111")
    assert fallback["title"] == "回退标题"

    # A host title that is itself a KOS command must not become a session name.
    host.titles["chat-command"] = "/attach 知识图谱"
    command_payload = {"title": "回退标题"}
    await action_mod._apply_host_chat_title(command_payload, "chat-command")
    assert command_payload["title"] == "回退标题"

    # The optional attached badge is host-only display state; it never enters DB III.
    host.titles["chat-badge"] = "✦ 带徽章标题"
    badge_payload = {"title": "回退标题"}
    await action_mod._apply_host_chat_title(badge_payload, "chat-badge")
    assert badge_payload["title"] == "带徽章标题"
    filter_badge_payload = {"title": "回退标题"}
    await filter_mod._apply_host_chat_title(filter_badge_payload, "chat-badge")
    assert filter_badge_payload["title"] == "带徽章标题"


class _FakeOwuiChatsWithStatus(_FakeOwuiHost):
    """Host stand-in that also stores one chat_message row per (chat, message) pair."""

    def __init__(self, initial_messages=None) -> None:
        super().__init__()
        self.messages = {
            chat_id: {message_id: dict(message) for message_id, message in rows.items()}
            for chat_id, rows in (initial_messages or {}).items()
        }

    async def get_message_by_id_and_message_id(self, chat_id: str, message_id: str):
        return self.messages.get(chat_id, {}).get(message_id)

    async def upsert_message_to_chat_by_id_and_message_id(self, chat_id: str, message_id: str, patch):
        row = self.messages.setdefault(chat_id, {}).setdefault(message_id, {"id": message_id})
        row.update(patch)
        return {"id": chat_id}


class _FakeOwuiRevokeHost:
    """Host stand-in for Tags / Chats / ChatMessages with Open WebUI tag-refcount semantics."""

    def __init__(self) -> None:
        self.tags = {
            "chat-1": ["my-manual-tag", "域·Knowledge_graph", "姿·学习探索"],
            "chat-2": ["姿·学习探索"],
        }
        # How many resources carry each tag name, across the whole workspace.
        self.tag_usage = {"my-manual-tag": 1, "域·Knowledge_graph": 1, "姿·学习探索": 2}
        self.titles = {"chat-1": "✦ 知识图谱与语义网", "chat-2": "另一个会话"}
        self.messages = {
            "chat-1": {
                "m-1": {
                    "id": "m-1",
                    "statusHistory": [
                        {"description": "KOS 自主挂载：正在预热五维候选与分类目录骨架…", "done": False},
                        {"description": "已自动挂载至 Human KOS（4 维 · 7 锚点）", "done": True},
                        {"description": "转写完成（3 段）", "done": True, "hidden": True},
                    ],
                }
            }
        }

    async def get_tags_by_resource(self, resource_type: str, resource_id: str):
        return [_FakeOwuiTag(name) for name in self.tags.get(resource_id, [])]

    async def set_resource_tags(self, resource_type: str, resource_id: str, names, user_id: str):
        old = list(self.tags.get(resource_id, []))
        self.tags[resource_id] = list(names)
        for name in old:
            if name in self.tags[resource_id]:
                continue
            self.tag_usage[name] = self.tag_usage.get(name, 1) - 1
            if self.tag_usage[name] <= 0:
                del self.tag_usage[name]

    async def get_tags_by_resources(self, resource_type: str, resource_ids):
        return {rid: [{"name": name} for name in self.tags.get(rid, [])] for rid in resource_ids}

    async def get_chat_title_by_id(self, chat_id: str):
        return self.titles.get(chat_id)

    async def update_chat_title_by_id(self, chat_id: str, title: str):
        self.titles[chat_id] = title
        return {"id": chat_id, "title": title}

    async def get_messages_map_by_chat_id(self, chat_id: str, db=None):
        rows = self.messages.get(chat_id)
        return {mid: dict(message) for mid, message in rows.items()} if rows else None

    async def upsert_message_to_chat_by_id_and_message_id(self, chat_id: str, message_id: str, patch):
        row = self.messages.setdefault(chat_id, {}).setdefault(message_id, {"id": message_id})
        row.update(patch)
        return {"id": chat_id}


def _install_revoke_host(monkeypatch: pytest.MonkeyPatch, host: _FakeOwuiRevokeHost):
    import sys
    import types

    owui_pkg = types.ModuleType("open_webui")
    models_pkg = types.ModuleType("open_webui.models")
    chats_mod = types.ModuleType("open_webui.models.chats")
    tags_mod = types.ModuleType("open_webui.models.tags")
    messages_mod = types.ModuleType("open_webui.models.chat_messages")
    chats_mod.Chats = host
    tags_mod.Tags = host
    messages_mod.ChatMessages = host
    monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)
    monkeypatch.setitem(sys.modules, "open_webui.models.tags", tags_mod)
    monkeypatch.setitem(sys.modules, "open_webui.models.chat_messages", messages_mod)


@pytest.mark.asyncio
async def test_revoke_projection_keeps_shared_tags_and_collapses_trail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-18 (B): revoking clears KOS tags/trail but keeps labels other sessions still use."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_revoke"
    )
    host = _FakeOwuiRevokeHost()
    _install_revoke_host(monkeypatch, host)
    events = []

    async def emitter(ev):
        events.append(ev)

    summary = await filter_mod._revoke_kos_projection(
        "chat-1", {"id": "user-1"}, "已撤销该会话的 KOS 挂载（回收 7 条映射）", emitter
    )

    # This chat keeps only the tag the user added; the shared label stays for the other chat.
    assert host.tags["chat-1"] == ["my-manual-tag"]
    assert host.tags["chat-2"] == ["姿·学习探索"]
    assert "域·Knowledge_graph" not in host.tag_usage
    assert host.tag_usage["姿·学习探索"] == 1
    assert summary["tags_removed"] == ["域·Knowledge_graph", "姿·学习探索"]
    assert summary["trail_messages"] == 1

    # The whole mount trail collapses to a single revocation line, unrelated entries stay.
    trail = host.messages["chat-1"]["m-1"]["statusHistory"]
    assert [entry["description"] for entry in trail] == [
        "转写完成（3 段）",
        "已撤销该会话的 KOS 挂载（回收 7 条映射）",
    ]
    assert trail[-1][filter_mod._KOS_STATUS_FLAG] is True

    # Optional title badge is part of the projection and goes away with it.
    assert host.titles["chat-1"] == "知识图谱与语义网"
    assert summary["title_unbadged"] is True
    kinds = [event["type"] for event in events]
    assert "chat:tags" in kinds and "chat:title" in kinds


@pytest.mark.asyncio
async def test_attach_detach_command_deletes_session_and_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/attach detach` revokes the mount (B): DB III row plus tags and trail, reported as plugin output."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_detach"
    )
    host = _FakeOwuiRevokeHost()
    _install_revoke_host(monkeypatch, host)
    filt = filter_mod.Filter()
    calls = []

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, (kwargs.get("params") or {})))
        return {
            "deleted": True,
            "session_uid": "sess_test",
            "source_client": "open_webui",
            "external_session_id": "chat-1",
            "mappings_removed": 7,
            "activation_reclaimed": 0,
        }

    monkeypatch.setattr(filt, "_request_json", fake_request)
    events = []

    async def emitter(ev):
        events.append(ev)

    messages = [{"role": "user", "content": "/attach detach"}]
    assert filter_mod._ATTACH_DETACH_RE.match("/attach detach")
    await filt._handle_detach(emitter, messages, "chat-1", {"id": "user-1"})

    assert calls[0][0] == "DELETE"
    assert calls[0][1] == "/v1/bridge/sessions/by-external"
    assert calls[0][2]["external_session_id"] == "chat-1"
    assert host.tags["chat-1"] == ["my-manual-tag"]
    assert host.tag_usage["姿·学习探索"] == 1
    last = host.messages["chat-1"]["m-1"]["statusHistory"][-1]["description"]
    assert last == "已撤销该会话的 KOS 挂载（回收 7 条映射）"
    assert "已撤销该会话的 KOS 挂载" in messages[0]["content"]
    assert "回收 7 条映射" in messages[0]["content"]
    assert any(event["type"] == "status" for event in events)


@pytest.mark.asyncio
async def test_self_heal_revokes_projection_when_session_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mount deleted outside Open WebUI is cleaned on the next turn in that chat."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_heal"
    )
    host = _FakeOwuiRevokeHost()
    _install_revoke_host(monkeypatch, host)
    filt = filter_mod.Filter()

    async def fake_request(method, path, **kwargs):
        # The engine knows nothing about chat-1 any more.
        return [{"session_uid": "sess_other", "external_session_id": "chat-2"}]

    monkeypatch.setattr(filt, "_request_json", fake_request)
    cleaned = await filt._self_heal_projection("chat-1", {"id": "user-1"}, None)
    assert cleaned == 1
    assert host.tags["chat-1"] == ["my-manual-tag"]
    assert host.tag_usage["姿·学习探索"] == 1
    assert host.messages["chat-1"]["m-1"]["statusHistory"][-1]["description"] == "已撤销该会话的 KOS 挂载"

    # A chat the engine still reports as mounted is left alone.
    host.tags["chat-3"] = ["域·Semantic_Web"]
    host.tag_usage["域·Semantic_Web"] = 1

    async def fake_request_mounted(method, path, **kwargs):
        return [
            {"session_uid": "sess_a", "external_session_id": "chat-2"},
            {"session_uid": "sess_b", "external_session_id": "chat-3"},
        ]

    monkeypatch.setattr(filt, "_request_json", fake_request_mounted)
    assert await filt._self_heal_projection("chat-3", {"id": "user-1"}, None) == 0
    assert host.tags["chat-3"] == ["域·Semantic_Web"]


@pytest.mark.asyncio
async def test_auto_attach_rerun_replaces_its_own_status_trail(monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-17: a repeated auto-attach replaces the previous StatusHistory trail instead of stacking.

    Open WebUI only appends `status` events to the message trail, so before this fix every
    re-run left the whole previous run above the new one. The Action now clears its own
    entries up front and hands the cleaned trail back through `messages[]`, which the host
    merges into its in-memory history before it saves the chat.
    """
    import sys
    import types

    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_status"
    )
    legacy_trail = [
        {"description": "KOS 自主挂载：正在预热五维候选与分类目录骨架…", "done": False},
        {"description": "初筛完成：5 分面 30 个候选 + 14 个分类目录骨架（hybrid）", "done": False},
        {"description": "单分面检索 DOMAIN「manga comics anime fando」→ 10 项", "done": False},
        {"description": "已自动挂载至 Human KOS（5 维 · 10 锚点）：DOMAIN:Comics", "done": True},
    ]
    foreign = {"description": "转写完成（3 段）", "done": True, "hidden": True}
    host = _FakeOwuiChatsWithStatus(
        {
            "chat-1": {
                "msg-1": {
                    "id": "msg-1",
                    "role": "assistant",
                    "content": "已完成 Bangumi 书籍排行分析。",
                    "statusHistory": [*legacy_trail, foreign],
                }
            }
        }
    )
    owui_pkg = types.ModuleType("open_webui")
    models_pkg = types.ModuleType("open_webui.models")
    chats_mod = types.ModuleType("open_webui.models.chats")
    chats_mod.Chats = host
    monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)

    events = []

    async def emitter(ev):
        events.append(ev)
        if ev["type"] == "status":
            # Persist exactly like the host emitter: append to the stored trail.
            host.messages["chat-1"]["msg-1"]["statusHistory"].append(ev["data"])

    act = action_mod.Action()

    async def fake_runner(body, __user__, __event_emitter__, __request__, __model__):
        await act._emit_status(__event_emitter__, "KOS 自主挂载：正在预热五维候选与分类目录骨架…", done=False)
        await act._emit_status(__event_emitter__, "已自动挂载至 Human KOS（4 维 · 7 锚点）：DOMAIN:Folklore", done=True)
        return {"status": "committed", "applied_count": 7}

    monkeypatch.setattr(act, "_run_attach", fake_runner)
    payload = {
        "chat_id": "chat-1",
        "id": "msg-1",
        "messages": [
            {"id": "user-1", "role": "user", "content": "聊聊骑士救公主这个母题。"},
            {"id": "msg-1", "role": "assistant", "content": "已完成 Bangumi 书籍排行分析。"},
        ],
    }

    res = await act.action(payload, __event_emitter__=emitter)
    stored = host.messages["chat-1"]["msg-1"]["statusHistory"]

    # The four legacy entries are gone, the unrelated one survives, the new run is flagged.
    assert [entry["description"] for entry in stored] == [
        foreign["description"],
        "KOS 自主挂载：正在预热五维候选与分类目录骨架…",
        "已自动挂载至 Human KOS（4 维 · 7 锚点）：DOMAIN:Folklore",
    ]
    assert all(entry.get(action_mod._KOS_STATUS_FLAG) is True for entry in stored[1:])
    assert foreign in stored

    # The response carries the cleaned trail so the tab cannot save the stale copy back,
    # and echoes the text the tab already has so the merge is not recorded as an edit.
    assert res["messages"] == [
        {"id": "msg-1", "content": "已完成 Bangumi 书籍排行分析。", "statusHistory": stored},
    ]

    # A third run replaces the second one instead of growing the trail.
    events.clear()
    res2 = await act.action(payload, __event_emitter__=emitter)
    stored2 = host.messages["chat-1"]["msg-1"]["statusHistory"]
    assert len(stored2) == len(stored) == 3
    assert res2["messages"][0]["statusHistory"] == stored2

    # Incognito chats and payloads without a message id never touch host tables.
    assert await action_mod._clear_previous_kos_status("temporary:session:1", "msg-1") == 0
    assert await action_mod._clear_previous_kos_status("chat-1", "") == 0
    assert await action_mod._status_history_sync("temporary:session:1", "msg-1") == {}


class _FakeOwuiRegenHost(_FakeOwuiHost):
    """Host stand-in with tags, titles and a message tree for regeneration work."""

    def __init__(self, initial_tags=None, initial_titles=None, initial_messages=None) -> None:
        super().__init__(initial_tags=initial_tags, initial_titles=initial_titles)
        self.messages = {
            chat_id: {message_id: dict(message) for message_id, message in rows.items()}
            for chat_id, rows in (initial_messages or {}).items()
        }

    async def get_message_by_id_and_message_id(self, chat_id: str, message_id: str):
        message = self.messages.get(chat_id, {}).get(message_id)
        return dict(message) if isinstance(message, dict) else None

    async def upsert_message_to_chat_by_id_and_message_id(self, chat_id: str, message_id: str, patch):
        row = self.messages.setdefault(chat_id, {}).setdefault(message_id, {"id": message_id})
        row.update(patch)
        return {"id": chat_id}

    async def get_messages_map_by_chat_id(self, chat_id: str, db=None):
        rows = self.messages.get(chat_id)
        return {mid: dict(message) for mid, message in rows.items()} if rows else None


def _assistant_payload(message_id: str, *, content: str = "已挂载") -> dict:
    return {
        "id": message_id,
        "role": "assistant",
        "content": content,
        "output": [
            {
                "type": "message",
                "id": f"msg_{message_id}",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content}],
            }
        ],
    }


@pytest.mark.asyncio
async def test_filter_regenerated_attach_command_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-19: regenerating a /attach* command reuses the receipt and never replays its side effects."""
    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_replay"
    )
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_replay"
    )
    chat_id = "chat-regen-command"
    host = _FakeOwuiRegenHost(
        initial_titles={chat_id: "重新生成命令测试"},
        initial_messages={
            chat_id: {
                "u1": {"id": "u1", "role": "user", "content": "/attach", "childrenIds": ["a1"], "meta": {}},
                "a1": {"id": "a1", "role": "assistant", "content": "", "statusHistory": []},
            }
        },
    )
    _install_revoke_host(monkeypatch, host)

    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            proc_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            calls = {"n": 0}

            async def fake_host_llm(messages, tools):
                calls["n"] += 1
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_commit_replay",
                            "type": "function",
                            "function": {
                                "name": "kos_commit_attach",
                                "arguments": json.dumps(
                                    {
                                        "bindings": [
                                            {
                                                "facet_type": "PROCESS",
                                                "node_id": proc_node.node_id,
                                                "confidence": 0.93,
                                                "reason": "单分面检索核验了 LLM 上下文管理过程，breadcrumb 与对话一致",
                                            }
                                        ],
                                        "rationale": "核验后自主挂载",
                                    }
                                ),
                            },
                        }
                    ],
                }

            filt = filter_mod.Filter(http_client=client, llm_caller=fake_host_llm)
            filt.valves.retrieval_mode = "bm25"
            filt.valves.max_auto_steps = 1
            events = []

            async def emitter(ev):
                events.append(ev)

            first_body = {
                "chat_id": chat_id,
                "metadata": {
                    "title": "重新生成命令测试",
                    "message_id": "a1",
                    "user_message_id": "u1",
                    "user_message": {"id": "u1", "childrenIds": ["a1"], "content": "/attach"},
                },
                "messages": [
                    {"role": "user", "content": "请解释大语言模型的上下文管理机制。"},
                    {"role": "assistant", "content": "上下文管理包含窗口裁剪、摘要压缩与外部检索。"},
                    {"role": "user", "content": "/attach"},
                ],
            }
            first_inlet = await filt.inlet(first_body, __event_emitter__=emitter)
            assert first_inlet["max_tokens"] == 16
            assert calls["n"] == 1
            assert bridge.get_stats()["sessions"] == 1
            assert bridge.get_stats()["mappings"] == 1
            assert host.messages[chat_id]["u1"]["meta"]["kos_command_receipt"]["command"] == "/attach"
            filter_session = bridge.get_session_by_external("open_webui", chat_id)
            assert filter_session is not None
            assert filter_session.metadata["assistant_message_id"] == "a1"

            first_outlet = await filt.outlet(
                {
                    "chat_id": chat_id,
                    "messages": [
                        {"id": "u1", "role": "user", "content": "/attach"},
                        _assistant_payload("a1"),
                    ],
                },
                __event_emitter__=emitter,
            )
            first_text = first_outlet["messages"][-1]["content"]

            activations = {a.node_id: a.touch_count for a in bridge.list_activations()}
            host.messages[chat_id]["u1"]["childrenIds"] = ["a1", "a2"]
            host.messages[chat_id]["a2"] = {
                "id": "a2",
                "role": "assistant",
                "content": "",
                "statusHistory": [],
            }
            events.clear()
            replay_body = {
                "chat_id": chat_id,
                "metadata": {
                    "title": "重新生成命令测试",
                    "message_id": "a2",
                    "user_message_id": "u1",
                    "user_message": {"id": "u1", "childrenIds": ["a1", "a2"], "content": "/attach"},
                },
                "tool_ids": ["server:mcp:human-kos-engine"],
                "messages": [
                    {"role": "user", "content": "请解释大语言模型的上下文管理机制。"},
                    {"role": "assistant", "content": "上下文管理包含窗口裁剪、摘要压缩与外部检索。"},
                    {"role": "user", "content": "/attach"},
                ],
            }
            replayed = await filt.inlet(replay_body, __event_emitter__=emitter)
            assert replayed["max_tokens"] == 16
            assert replayed["tools"] == [] if "tools" in replayed else True
            assert calls["n"] == 1, "regenerate must not run the sidecar again"
            assert bridge.get_stats()["mappings"] == 1
            assert {a.node_id: a.touch_count for a in bridge.list_activations()} == activations
            assert any(
                e["type"] == "status" and "未重复执行" in e["data"]["description"] for e in events
            )

            replay_outlet = await filt.outlet(
                {
                    "chat_id": chat_id,
                    "messages": [
                        {"id": "u1", "role": "user", "content": "/attach"},
                        _assistant_payload("a2"),
                    ],
                },
                __event_emitter__=emitter,
            )
            assert replay_outlet["messages"][-1]["content"] == first_text
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_filter_regenerated_detach_command_keeps_current_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-19 (destructive case): regenerating an old /attach detach must not delete the current mount."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_detach_replay"
    )
    chat_id = "chat-regen-detach"
    host = _FakeOwuiRegenHost(
        initial_titles={chat_id: "重新生成 detach 测试"},
        initial_messages={
            chat_id: {
                "u1": {
                    "id": "u1",
                    "role": "user",
                    "content": "/attach detach",
                    "childrenIds": ["a1", "a2"],
                    "meta": {
                        "kos_command_receipt": {
                            "command": "/attach detach",
                            "text": "<details><summary>已撤销</summary></details>",
                        }
                    },
                },
                "a1": {"id": "a1", "role": "assistant", "content": "旧撤销结果"},
                "a2": {"id": "a2", "role": "assistant", "parentId": "u1", "content": ""},
            }
        },
    )
    _install_revoke_host(monkeypatch, host)
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": "当前挂载",
                        "content_text": "正文",
                        "turn_count": 2,
                        "metadata": {"regeneration_index": 1},
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                },
            )
            assert bridge.get_session_by_external("open_webui", chat_id) is not None

            filt = filter_mod.Filter(http_client=client)
            events = []

            async def emitter(ev):
                events.append(ev)

            out = await filt.inlet(
                {
                    "chat_id": chat_id,
                    "metadata": {
                        "message_id": "a2",
                        "user_message_id": "u1",
                        "user_message": {"id": "u1", "childrenIds": ["a1", "a2"]},
                    },
                    "messages": [{"role": "user", "content": "/attach detach"}],
                },
                __event_emitter__=emitter,
            )
            assert out["max_tokens"] == 16
            assert bridge.get_session_by_external("open_webui", chat_id) is not None
            assert any(
                e["type"] == "status" and "未重复执行" in e["data"]["description"] for e in events
            )
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_filter_regenerated_sibling_inherits_session_mount_status(tmp_path: Path) -> None:
    """BUG-20: a regenerated normal reply shows the session-level KOS mount summary."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_inherit"
    )
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            chat_id = "chat-regen-status"
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": "重新生成状态测试",
                        "content_text": "正文",
                        "turn_count": 2,
                        "metadata": {"regeneration_index": 1},
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                },
            )
            filt = filter_mod.Filter(http_client=client)
            events = []

            async def emitter(ev):
                events.append(ev)

            first = await filt.inlet(
                {
                    "chat_id": chat_id,
                    "metadata": {
                        "message_id": "a1",
                        "user_message_id": "u1",
                        "user_message": {"id": "u1", "childrenIds": ["a1"]},
                    },
                    "messages": [{"role": "user", "content": "继续分析"}],
                },
                __event_emitter__=emitter,
            )
            assert first["chat_id"] == chat_id
            assert not any(e["type"] == "status" for e in events)

            events.clear()
            await filt.inlet(
                {
                    "chat_id": chat_id,
                    "metadata": {
                        "message_id": "a2",
                        "user_message_id": "u1",
                        "user_message": {"id": "u1", "childrenIds": ["a1", "a2"]},
                    },
                    "messages": [{"role": "user", "content": "继续分析"}],
                },
                __event_emitter__=emitter,
            )
            statuses = [e["data"] for e in events if e["type"] == "status"]
            assert any(
                "Human KOS 会话已挂载" in s["description"] and "重新生成继承" in s["description"]
                for s in statuses
            )
            assert all(s.get(filter_mod._KOS_STATUS_FLAG) is True for s in statuses)
    finally:
        bridge.close()
        ws.close()


def test_should_reset_session_generation_rules() -> None:
    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_genrules"
    )
    assert action_mod._should_reset_session({"metadata": {"regeneration_index": 1}}, 2) is True
    assert action_mod._should_reset_session({"metadata": {"regeneration_index": 2}}, 2) is False
    assert action_mod._should_reset_session({"metadata": {"regeneration_index": 2}}, 1) is True
    assert action_mod._should_reset_session({"metadata": {}}, 1) is False
    assert action_mod._should_reset_session({"metadata": {}}, 2) is True
    assert action_mod._should_reset_session(None, 2) is False

    edit_branch = {"chain": {"a2", "u2"}, "user_has_siblings": True}
    # Edit + Send: the old user-message branch is gone even though the reply ordinal is 1.
    assert (
        action_mod._should_reset_session(
            {"metadata": {"regeneration_index": 1, "assistant_message_id": "a1"}}, 1, edit_branch
        )
        is True
    )
    assert (
        action_mod._should_reset_session(
            {"metadata": {"regeneration_index": 1, "assistant_message_id": "a2"}}, 1, edit_branch
        )
        is False
    )
    # Legacy records without the anchor treat a user-message sibling as a branch.
    assert (
        action_mod._should_reset_session(
            {"metadata": {"regeneration_index": 1}}, 1, edit_branch
        )
        is True
    )
    # A normal later turn is not a branch even when the old anchor was not stored.
    assert (
        action_mod._should_reset_session(
            {"metadata": {"regeneration_index": 1}},
            1,
            {"chain": {"a1", "u1"}, "user_has_siblings": False},
        )
        is False
    )
    # A mount from an ancestor turn survives editing a later turn on the same branch.
    assert (
        action_mod._should_reset_session(
            {"metadata": {"regeneration_index": 1, "assistant_message_id": "a1"}},
            1,
            {"chain": {"a2", "u1", "a1"}, "user_has_siblings": True},
        )
        is False
    )


@pytest.mark.asyncio
async def test_action_new_sibling_resets_and_reattaches_with_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-23: clicking auto-attach on a regenerated sibling wipes the old mount, then reattaches."""
    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_regen"
    )
    chat_id = "chat-regen-action"
    host = _FakeOwuiRegenHost(
        initial_tags={chat_id: ["my-manual-tag", "域·Old_anchor"]},
        initial_titles={chat_id: "✦ 旧标题"},
        initial_messages={
            chat_id: {
                "u1": {"id": "u1", "role": "user", "content": "旧问题", "childrenIds": ["a1", "a2"]},
                "a1": {
                    "id": "a1",
                    "role": "assistant",
                    "content": "旧回复",
                    "statusHistory": [
                        {"description": "已自动挂载至 Human KOS（4 维 · 7 锚点）", "done": True},
                        {"description": "转写完成（3 段）", "done": True, "hidden": True},
                    ],
                },
                "a2": {"id": "a2", "role": "assistant", "parentId": "u1", "content": "", "statusHistory": []},
            }
        },
    )
    _install_revoke_host(monkeypatch, host)

    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            old_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            new_node = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False).sections[0].roots[0]
            seeded = await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": "旧标题",
                        "content_text": "旧正文",
                        "turn_count": 2,
                        "metadata": {"regeneration_index": 1},
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": old_node.node_id}],
                },
            )
            old_session_uid = seeded.json()["session"]["session_uid"]

            async def fake_host_llm(messages, tools):
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_commit_regen",
                            "type": "function",
                            "function": {
                                "name": "kos_commit_attach",
                                "arguments": json.dumps(
                                    {
                                        "bindings": [
                                            {
                                                "facet_type": "STANCE",
                                                "node_id": new_node.node_id,
                                                "confidence": 0.9,
                                                "reason": "新分支讨论以思想实验展开，匹配该认知姿态",
                                            }
                                        ],
                                        "rationale": "新 sibling 独立重挂",
                                    }
                                ),
                            },
                        }
                    ],
                }

            events = []

            async def emitter(ev):
                events.append(ev)
                if ev["type"] == "status":
                    host.messages[chat_id]["a2"]["statusHistory"].append(ev["data"])

            act = action_mod.Action(http_client=client, llm_caller=fake_host_llm)
            act.valves.retrieval_mode = "bm25"
            act.valves.max_steps = 1
            act.valves.mark_attached_badge_in_title = True
            result = await act.action(
                {
                    "chat_id": chat_id,
                    "id": "a2",
                    "messages": [
                        {"id": "u1", "role": "user", "content": "旧问题"},
                        {"id": "a2", "role": "assistant", "content": ""},
                    ],
                },
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert result["status"] == "committed"
            assert bridge.get_session(old_session_uid) is None
            session = bridge.get_session_by_external("open_webui", chat_id)
            assert session is not None
            assert session.metadata["regeneration_index"] == 2
            assert {m.node_id for m in session.mappings} == {new_node.node_id}
            assert old_node.node_id not in {a.node_id for a in bridge.list_activations()}

            assert host.resource_tags[chat_id][0] == "my-manual-tag"
            assert "域·Old_anchor" not in host.resource_tags[chat_id]
            assert any(name.startswith("姿·") for name in host.resource_tags[chat_id])
            assert host.titles[chat_id] == "✦ 旧标题"
            assert [e["description"] for e in host.messages[chat_id]["a1"]["statusHistory"]] == [
                "转写完成（3 段）"
            ]
            assert any(
                e["description"].startswith("已自动挂载至 Human KOS")
                for e in host.messages[chat_id]["a2"]["statusHistory"]
            )
            synced = {entry["id"] for entry in result.get("messages") or []}
            assert "a1" in synced
            assert any(
                ev["type"] == "status" and "已自动挂载至 Human KOS" in ev["data"]["description"]
                for ev in events
            )
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_filter_edit_send_branch_inherits_session_mount_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing a sent user message and pressing Send creates a user-message sibling branch."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_edit_status"
    )
    chat_id = "chat-edit-status"
    host = _FakeOwuiRegenHost(
        initial_messages={
            chat_id: {
                "u1": {
                    "id": "u1",
                    "role": "user",
                    "content": "旧问题",
                    "parentId": None,
                    "childrenIds": ["a1"],
                },
                "a1": {
                    "id": "a1",
                    "role": "assistant",
                    "parentId": "u1",
                    "content": "旧回复",
                },
                "u2": {
                    "id": "u2",
                    "role": "user",
                    "content": "编辑后的问题",
                    "parentId": None,
                    "childrenIds": ["a2"],
                },
                "a2": {
                    "id": "a2",
                    "role": "assistant",
                    "parentId": "u2",
                    "content": "",
                },
            }
        },
    )
    _install_revoke_host(monkeypatch, host)
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": "编辑分支状态测试",
                        "content_text": "旧分支正文",
                        "turn_count": 2,
                        "metadata": {
                            "regeneration_index": 1,
                            "assistant_message_id": "a1",
                        },
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": node.node_id}],
                },
            )
            filt = filter_mod.Filter(http_client=client)
            events = []

            async def emitter(ev):
                events.append(ev)

            out = await filt.inlet(
                {
                    "chat_id": chat_id,
                    "metadata": {
                        "message_id": "a2",
                        "user_message_id": "u2",
                        "user_message": {
                            "id": "u2",
                            "parentId": None,
                            "childrenIds": ["a2"],
                        },
                    },
                    "messages": [{"role": "user", "content": "编辑后的问题"}],
                },
                __event_emitter__=emitter,
            )
            assert out["chat_id"] == chat_id
            statuses = [e["data"] for e in events if e["type"] == "status"]
            assert any(
                "Human KOS 会话已挂载" in s["description"]
                and "编辑后继承" in s["description"]
                for s in statuses
            )
            assert not any("重新生成继承" in s["description"] for s in statuses)
            assert all(s.get(filter_mod._KOS_STATUS_FLAG) is True for s in statuses)
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_user_message_sibling_detection_ignores_internal_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timers/subagents write internal user messages into the tree; they are not edit branches."""
    filter_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_attach_filter.py", "kos_attach_filter_edit_internal"
    )
    chat_id = "chat-edit-internal"
    host = _FakeOwuiRegenHost(
        initial_messages={
            chat_id: {
                "a1": {"id": "a1", "role": "assistant", "childrenIds": ["u-normal", "u-timer"]},
                "u-normal": {"id": "u-normal", "role": "user", "parentId": "a1"},
                "u-timer": {
                    "id": "u-timer",
                    "role": "user",
                    "parentId": "a1",
                    "meta": {"internal": True, "type": "timer"},
                },
                "a2": {"id": "a2", "role": "assistant", "childrenIds": ["u-orig", "u-edit"]},
                "u-orig": {"id": "u-orig", "role": "user", "parentId": "a2"},
                "u-edit": {"id": "u-edit", "role": "user", "parentId": "a2"},
            }
        }
    )
    _install_revoke_host(monkeypatch, host)
    assert (
        await filter_mod._user_message_has_siblings(
            chat_id, "u-normal", {"id": "u-normal", "parentId": "a1"}
        )
        is False
    )
    assert (
        await filter_mod._user_message_has_siblings(
            chat_id, "u-edit", {"id": "u-edit", "parentId": "a2"}
        )
        is True
    )


@pytest.mark.asyncio
async def test_action_edit_send_branch_resets_and_reattaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edit + Send produces a new user-message branch; the old mount must not accumulate."""
    action_mod = _load_module(
        ADAPTER_DIR / "functions" / "kos_auto_attach_action.py", "kos_auto_attach_action_edit"
    )
    chat_id = "chat-edit-action"
    host = _FakeOwuiRegenHost(
        initial_tags={chat_id: ["my-manual-tag", "域·Old_anchor"]},
        initial_titles={chat_id: "✦ 旧标题"},
        initial_messages={
            chat_id: {
                "u1": {
                    "id": "u1",
                    "role": "user",
                    "content": "旧问题",
                    "parentId": None,
                    "childrenIds": ["a1"],
                },
                "a1": {
                    "id": "a1",
                    "role": "assistant",
                    "parentId": "u1",
                    "content": "旧回复",
                    "statusHistory": [
                        {"description": "已自动挂载至 Human KOS（4 维 · 7 锚点）", "done": True},
                        {"description": "转写完成（3 段）", "done": True, "hidden": True},
                    ],
                },
                "u2": {
                    "id": "u2",
                    "role": "user",
                    "content": "编辑后的问题",
                    "parentId": None,
                    "childrenIds": ["a2"],
                },
                "a2": {
                    "id": "a2",
                    "role": "assistant",
                    "parentId": "u2",
                    "content": "",
                    "statusHistory": [],
                },
            }
        },
    )
    _install_revoke_host(monkeypatch, host)
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            old_node = ws.search_facet("大语言模型", "PROCESS", mode="bm25", top_k=1)[0]
            new_node = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False).sections[0].roots[0]
            seeded = await client.post(
                "/v1/bridge/attach/confirm",
                json={
                    "session": {
                        "source_client": "open_webui",
                        "external_session_id": chat_id,
                        "title": "旧标题",
                        "content_text": "旧正文",
                        "turn_count": 2,
                        "metadata": {
                            "regeneration_index": 1,
                            "assistant_message_id": "a1",
                        },
                    },
                    "bindings": [{"facet_type": "PROCESS", "node_id": old_node.node_id}],
                },
            )
            old_session_uid = seeded.json()["session"]["session_uid"]

            async def fake_host_llm(messages, tools):
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_commit_edit",
                            "type": "function",
                            "function": {
                                "name": "kos_commit_attach",
                                "arguments": json.dumps(
                                    {
                                        "bindings": [
                                            {
                                                "facet_type": "STANCE",
                                                "node_id": new_node.node_id,
                                                "confidence": 0.9,
                                                "reason": "编辑后的新分支以思想实验展开，匹配该认知姿态",
                                            }
                                        ],
                                        "rationale": "编辑分支独立重挂",
                                    }
                                ),
                            },
                        }
                    ],
                }

            events = []

            async def emitter(ev):
                events.append(ev)
                if ev["type"] == "status":
                    host.messages[chat_id]["a2"]["statusHistory"].append(ev["data"])

            act = action_mod.Action(http_client=client, llm_caller=fake_host_llm)
            act.valves.retrieval_mode = "bm25"
            act.valves.max_steps = 1
            act.valves.mark_attached_badge_in_title = True
            result = await act.action(
                {
                    "chat_id": chat_id,
                    "id": "a2",
                    "messages": [
                        {"id": "u2", "role": "user", "content": "编辑后的问题"},
                        {"id": "a2", "role": "assistant", "content": ""},
                    ],
                },
                __user__={"id": "user-1"},
                __event_emitter__=emitter,
            )
            assert result["status"] == "committed"
            assert bridge.get_session(old_session_uid) is None
            session = bridge.get_session_by_external("open_webui", chat_id)
            assert session is not None
            # The reply ordinal is still 1 on the new user message; the branch anchor differs.
            assert session.metadata["regeneration_index"] == 1
            assert session.metadata["assistant_message_id"] == "a2"
            assert {m.node_id for m in session.mappings} == {new_node.node_id}
            assert old_node.node_id not in {a.node_id for a in bridge.list_activations()}

            assert host.resource_tags[chat_id][0] == "my-manual-tag"
            assert "域·Old_anchor" not in host.resource_tags[chat_id]
            assert any(name.startswith("姿·") for name in host.resource_tags[chat_id])
            assert host.titles[chat_id] == "✦ 旧标题"
            assert [e["description"] for e in host.messages[chat_id]["a1"]["statusHistory"]] == [
                "转写完成（3 段）"
            ]
            assert any(
                e["description"].startswith("已自动挂载至 Human KOS")
                for e in host.messages[chat_id]["a2"]["statusHistory"]
            )
    finally:
        bridge.close()
        ws.close()


@pytest.mark.asyncio
async def test_chat_title_sync_event_and_periodic_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """UPDATED title event + periodic Tool reconciliation against the live ASGI app."""
    import sys
    import types

    from kos_engine.bridge.models import SessionInput

    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            event_mod = _load_module(
                ADAPTER_DIR / "functions" / "kos_chat_title_sync.py", "kos_chat_title_sync_event"
            )
            tool_mod = _load_module(
                ADAPTER_DIR / "tools" / "kos_chat_title_sync_tool.py", "kos_chat_title_sync_tool"
            )

            seeded = bridge.upsert_session(
                SessionInput(
                    source_client="open_webui",
                    external_session_id="chat-title-event",
                    title="旧标题",
                    content_text="事件同步正文",
                    turn_count=2,
                )
            )[0]
            # Simulate the pre-fix polluted row on disk.
            bridge._con.execute(
                "UPDATE bridge_sessions SET title = ?, title_synced_at = ? WHERE session_uid = ?",
                ("✦ 旧标题", "2026-01-01T00:00:00Z", seeded.session_uid),
            )
            bridge._con.commit()

            host = _FakeOwuiHost(initial_titles={"chat-title-event": "✦ 新标题"})
            owui_pkg = types.ModuleType("open_webui")
            models_pkg = types.ModuleType("open_webui.models")
            chats_mod = types.ModuleType("open_webui.models.chats")
            chats_mod.Chats = host
            monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
            monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
            monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)

            evt = event_mod.Event(http_client=client)
            title_reads = 0
            original_get_chat_title = host.get_chat_title_by_id

            async def counting_get_chat_title(chat_id):
                nonlocal title_reads
                title_reads += 1
                return await original_get_chat_title(chat_id)

            host.get_chat_title_by_id = counting_get_chat_title

            # 0.14.3 adds chat.updated events for folder status / priority and tag colours.
            # They carry no title, so the handler must not re-read the host or POST title-sync.
            for data in (
                {"folder_id": "folder-1", "folder_status": "in_progress"},
                {"folder_id": "folder-1", "folder_priority": "high"},
                {"tag": "KOS"},
            ):
                await evt.event(
                    event={
                        "event": "chat.updated",
                        "subject": {"type": "chat", "id": "chat-title-event"},
                        "data": data,
                    },
                    __event_name__="chat.updated",
                )
            assert title_reads == 0
            assert bridge.get_session_by_external("open_webui", "chat-title-event").title == "✦ 旧标题"

            # The event payload carries an old title, but the handler re-reads the host.
            await evt.event(
                event={
                    "event": "chat.updated",
                    "subject": {"type": "chat", "id": "chat-title-event"},
                    "data": {"title": "旧标题"},
                },
                __event_name__="chat.updated",
            )
            synced = bridge.get_session_by_external("open_webui", "chat-title-event")
            assert synced is not None
            assert synced.title == "新标题"
            assert synced.title_synced_at != "2026-01-01T00:00:00Z"
            assert title_reads == 1

            # A renamed, mounted session is picked up by the periodic reconciler; an
            # unmounted chat title appearing in Open WebUI never creates a DB III row.
            second = bridge.upsert_session(
                SessionInput(
                    source_client="open_webui",
                    external_session_id="chat-title-2",
                    title="旧标题2",
                    content_text="周期性正文2",
                    turn_count=2,
                )
            )[0]
            bridge.upsert_session(
                SessionInput(
                    source_client="open_webui",
                    external_session_id="chat-title-3",
                    title="保留",
                    content_text="周期性正文3",
                    turn_count=2,
                )
            )
            host.titles.update(
                {
                    "chat-title-event": "✦ 新标题",
                    "chat-title-2": "✦ 名称2",
                    "unmounted-chat": "✦ 不应建账",
                }
            )
            requested: list = []

            async def fake_reader(ids):
                requested.append(list(ids))
                return {cid: host.titles.get(cid) for cid in ids}

            tool = tool_mod.Tools(http_client=client, host_title_reader=fake_reader)
            tool.valves.batch_size = 2
            summary = json.loads(await tool.sync_chat_titles())
            assert summary["status"] == "ok"
            assert summary["scanned_sessions"] == 3
            assert summary["queried_ids"] == 3
            assert summary["queries"] == 2  # 3 ids in batches of 2
            assert summary["changes"] == 1
            assert summary["updated"] == 1
            assert sorted(requested[0]) == ["chat-title-2", "chat-title-3", "chat-title-event"]
            assert bridge.get_session(second.session_uid).title == "名称2"
            assert bridge.get_session_by_external("open_webui", "chat-title-3").title == "保留"
            assert bridge.get_session_by_external("open_webui", "unmounted-chat") is None

            # dry-run reports the diff without writing; a later real run applies it.
            host.titles["chat-title-2"] = "✦ 再改"
            dry = json.loads(await tool.sync_chat_titles(dry_run=True))
            assert dry["changes"] == 1
            assert dry["updated"] == 0
            assert bridge.get_session(second.session_uid).title == "名称2"
            applied = json.loads(await tool.sync_chat_titles())
            assert applied["updated"] == 1
            assert bridge.get_session(second.session_uid).title == "再改"

            # The planner prefers a session's primary id over R4 aliases.
            changes, matched = tool_mod.plan_title_changes(
                [
                    {
                        "session_uid": "s1",
                        "external_session_id": "alias-1",
                        "title": "old",
                        "is_alias": True,
                    },
                    {
                        "session_uid": "s1",
                        "external_session_id": "primary-1",
                        "title": "old",
                        "is_alias": False,
                    },
                ],
                {"alias-1": "✦ Alias", "primary-1": "✦ Primary"},
            )
            assert matched == 1
            assert changes == [
                {"session_uid": "s1", "external_session_id": "primary-1", "title": "Primary"}
            ]
    finally:
        bridge.close()
        ws.close()


def test_title_sync_automation_template_valid() -> None:
    auto_path = ADAPTER_DIR / "automations" / "title_sync_rrule.json"
    auto = json.loads(auto_path.read_text(encoding="utf-8"))
    # v0.14.0 AutomationForm nests the trigger and action under data.
    assert "rrule" not in auto
    assert "action" not in auto
    auto_rule = auto["data"]["triggers"][0]["rrule"]
    rule = rrulestr(auto_rule, dtstart=datetime(2026, 12, 16, 0, 0))
    upcoming = [rule.after(datetime(2026, 12, 16, 0, 0))]
    assert upcoming[0] is not None
    assert "sync_chat_titles" in auto["data"]["action"]["code"]
    assert "sync_owui_projections" in auto["data"]["action"]["code"]
    assert auto["data"]["action"]["type"] == "code"
    # The Tool is approved through the server-owned action.tools field, not a tool_ids field.
    assert "tool_ids" not in auto


@pytest.mark.asyncio
async def test_projection_reconciliation_plan_and_tool() -> None:
    tool_mod = _load_module(
        ADAPTER_DIR / "tools" / "kos_chat_title_sync_tool.py", "kos_chat_title_sync_projection_test"
    )
    sessions = [
        {
            "external_session_id": "chat-a",
            "mappings": [
                {"facet_type": "DOMAIN", "canonical_label": "Dragon slayer (Tale)"},
                {"facet_type": "STANCE", "canonical_label": "学习探索"},
            ],
        },
        {
            "external_session_id": "chat-b",
            "mappings": [{"facet_type": "ACTIVITY", "canonical_label": "history of literature"}],
        },
        {
            "external_session_id": "chat-c",
            "mappings": [{"facet_type": "DOMAIN", "canonical_label": "not owned"}],
        },
        {
            "external_session_id": "chat-d",
            "mappings": [{"facet_type": "STANCE", "canonical_label": "学习探索"}],
        },
    ]
    tags_by_chat = {
        "chat-a": ["manual", "域·Old", "姿·旧", "other"],
        "chat-d": ["姿·学习探索", "manual-d"],
        "chat-orphan": ["manual-orphan", "域·Gone", "法·Gone"],
    }
    owned = {"chat-a", "chat-b", "chat-d"}

    changes, orphans = tool_mod.plan_projection_changes(sessions, tags_by_chat, owned)
    by_chat = {item["chat_id"]: item for item in changes}
    assert set(by_chat) == {"chat-a", "chat-b"}
    assert by_chat["chat-a"]["merged_names"] == [
        "manual",
        "other",
        "域·Dragon_slayer_(Tale)",
        "姿·学习探索",
    ]
    assert by_chat["chat-a"]["tags_added"] == ["域·Dragon_slayer_(Tale)", "姿·学习探索"]
    assert by_chat["chat-a"]["tags_removed"] == ["域·Old", "姿·旧"]
    assert by_chat["chat-b"]["merged_names"] == ["活·history_of_literature"]
    assert [item["chat_id"] for item in orphans] == ["chat-orphan"]
    assert orphans[0]["merged_names"] == ["manual-orphan"]

    class FakeProjectionHost:
        def __init__(self) -> None:
            self.applied = []
            self.revoked = []

        async def load_user_chat_tags(self, user_id):
            assert user_id == "user-1"
            return tags_by_chat

        async def load_owned_chat_ids(self, user_id, chat_ids):
            return owned

        async def apply_session_tags(self, chat_id, merged_names, desired_specs, user_id):
            self.applied.append((chat_id, list(merged_names), list(desired_specs)))

        async def revoke_orphan_chat(self, chat_id, current_names, user_id):
            self.revoked.append(chat_id)
            return {"tags_removed": 2, "status_messages": 1, "title_unbadged": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/bridge/sessions":
            return httpx.Response(200, json=sessions)
        return httpx.Response(404)

    host = FakeProjectionHost()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
        tool = tool_mod.Tools(http_client=client, projection_host=host)
        summary = json.loads(await tool.sync_owui_projections(__user__={"id": "user-1"}))
        assert summary["status"] == "ok"
        assert summary["scanned_sessions"] == 4
        assert summary["owned_sessions"] == 3
        assert summary["session_tag_changes"] == 2
        assert summary["tags_added"] == 3
        assert summary["tags_removed"] == 2
        assert summary["orphan_chats"] == 1
        assert summary["orphan_chats_cleaned"] == 1
        assert summary["orphan_tags_removed"] == 2
        assert summary["orphan_status_messages_cleaned"] == 1
        assert summary["orphan_titles_unbadged"] == 1
        assert [item[0] for item in host.applied] == ["chat-a", "chat-b"]
        assert host.revoked == ["chat-orphan"]

        # dry-run computes the same plan without applying anything.
        dry_host = FakeProjectionHost()
        dry_tool = tool_mod.Tools(http_client=client, projection_host=dry_host)
        dry = json.loads(await dry_tool.sync_owui_projections(dry_run=True, __user__={"id": "user-1"}))
        assert dry["dry_run"] is True
        assert dry["session_tag_changes"] == 2
        assert dry["orphan_chats"] == 1
        assert dry_host.applied == [] and dry_host.revoked == []

        missing_user = json.loads(await tool.sync_owui_projections())
        assert missing_user["status"] == "error"


@pytest.mark.asyncio
async def test_projection_host_revokes_orphan_tags_status_and_badge(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    tool_mod = _load_module(
        ADAPTER_DIR / "tools" / "kos_chat_title_sync_tool.py", "kos_chat_title_sync_host_test"
    )

    class FakeTags:
        def __init__(self) -> None:
            self.set_calls = []
            self.color_calls = []

        async def set_resource_tags(self, resource_type, resource_id, names, user_id):
            self.set_calls.append((resource_type, resource_id, list(names), user_id))

        async def update_tag_color_by_name_and_user_id(self, name, user_id, color):
            self.color_calls.append((name, user_id, color))

    class FakeChatMessages:
        def __init__(self) -> None:
            self.messages = {
                "m1": {
                    "statusHistory": [
                        {"description": "user-visible custom status", "done": True},
                        {"description": "KOS 自主挂载：预热", "kos_auto_attach": True},
                        {"description": "已挂载 1 个五维锚点至 DB III", "done": True},
                    ]
                },
                "m2": {"statusHistory": [{"description": "not KOS", "done": True}]},
            }

        async def get_messages_map_by_chat_id(self, chat_id):
            return self.messages

    class FakeChats:
        def __init__(self) -> None:
            self.title = "✦ 示例挂载会话"
            self.updated_status = {}

        async def get_chat_title_by_id(self, chat_id):
            return self.title

        async def update_chat_title_by_id(self, chat_id, title):
            self.title = title
            return {"id": chat_id, "title": title}

        async def upsert_message_to_chat_by_id_and_message_id(self, chat_id, message_id, patch):
            self.updated_status[message_id] = patch

    tags = FakeTags()
    chat_messages = FakeChatMessages()
    chats = FakeChats()
    owui_pkg = types.ModuleType("open_webui")
    models_pkg = types.ModuleType("open_webui.models")
    tags_mod = types.ModuleType("open_webui.models.tags")
    chat_messages_mod = types.ModuleType("open_webui.models.chat_messages")
    chats_mod = types.ModuleType("open_webui.models.chats")
    tags_mod.Tags = tags
    chat_messages_mod.ChatMessages = chat_messages
    chats_mod.Chats = chats
    monkeypatch.setitem(sys.modules, "open_webui", owui_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models", models_pkg)
    monkeypatch.setitem(sys.modules, "open_webui.models.tags", tags_mod)
    monkeypatch.setitem(sys.modules, "open_webui.models.chat_messages", chat_messages_mod)
    monkeypatch.setitem(sys.modules, "open_webui.models.chats", chats_mod)

    host = tool_mod._OpenWebUIProjectionHost()
    await host.apply_session_tags(
        "chat-a",
        ["manual", "域·Dragon_slayer_(Tale)"],
        [("域·Dragon_slayer_(Tale)", "blue")],
        "user-1",
    )
    assert tags.set_calls == [("chat", "chat-a", ["manual", "域·Dragon_slayer_(Tale)"], "user-1")]
    assert tags.color_calls == [("域·Dragon_slayer_(Tale)", "user-1", "blue")]

    summary = await host.revoke_orphan_chat(
        "chat-a",
        ["manual", "域·Old", "法·Gone"],
        "user-1",
    )
    assert summary == {"tags_removed": 2, "status_messages": 1, "title_unbadged": 1}
    assert tags.set_calls[-1] == ("chat", "chat-a", ["manual"], "user-1")
    kept = chats.updated_status["m1"]["statusHistory"]
    assert [entry["description"] for entry in kept] == [
        "user-visible custom status",
        "已撤销该会话的 KOS 挂载",
    ]
    assert "m2" not in chats.updated_status
    assert chats.title == "示例挂载会话"

