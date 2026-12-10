"""Offline contract verification tests for the Open WebUI v0.13.4–v0.14.0 zero-fork thin adapter kit (P3-A7).

Validates directly against Open WebUI v0.13.4 specifications (re-checked against
v0.13.5 on 2026-12-07 and v0.14.0 on 2026-12-09) inspected in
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
# (that file is byte-identical in v0.13.5 and v0.14.0, verified 2026-12-09)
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
    """Valve `purge` deletes immediately; `chat.deleted_all` bulk-purges one client only."""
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

            # 3b. mark mode is the default for the bulk event, so nothing is silently lost
            await ev.event(event={"event": "chat.deleted_all"}, __event_name__="chat.deleted_all")
            assert bridge.get_stats()["sessions"] == 2

            # 3c. explicit bulk purge only touches the named client
            ev.valves = ev.Valves(on_chat_deleted_all="purge")
            await ev.event(event={"event": "chat.deleted_all"}, __event_name__="chat.deleted_all")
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
                                            {"facet_type": "PROCESS", "node_id": proc_node, "confidence": 0.94},
                                            {"facet_type": "STANCE", "node_id": stance_node, "confidence": 0.89},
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

            async def fake_host_llm(messages, tools):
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
                                            {"facet_type": "PROCESS", "node_id": proc_node.node_id, "confidence": 0.92},
                                            {"facet_type": "STANCE", "node_id": stance_node, "confidence": 0.88},
                                        ],
                                        "rationale": "自主识别 LLM 讨论并直接挂载",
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
