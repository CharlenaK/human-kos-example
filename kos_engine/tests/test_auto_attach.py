"""Tests for FEAT-18 autonomous /attach orchestrator (prepare/step host-LLM loop & direct runner)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kos_engine.api.http_app import create_app
from kos_engine.bridge.auto_attach import run_auto_attach
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.bridge.models import AutoAttachDirectRequest, SessionInput
from kos_engine.core.workspace import KosWorkspace

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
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


@pytest.fixture()
def env(tmp_path: Path):
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    app = create_app(ws, bridge)
    client = TestClient(app)
    yield ws, bridge, client
    bridge.close()
    ws.close()


def test_auto_attach_prepare_and_multistep_tree_drill_commit(env) -> None:
    ws, bridge, client = env
    t0 = time.perf_counter()

    r_prep = client.post(
        "/v1/bridge/attach/auto/prepare",
        json={
            "query_text": "讨论大语言模型与知识图谱检索中的机器学习与信息安全架构",
            "mode": "bm25",
            "top_k_per_facet": 5,
            "max_steps": 4,
        },
    )
    assert r_prep.status_code == 200
    prep = r_prep.json()
    assert len(prep["messages"]) == 2
    assert prep["messages"][0]["role"] == "system"
    assert "STANCE" in prep["messages"][1]["content"]
    tool_names = {t["function"]["name"] for t in prep["tools"]}
    assert {
        "kos_list_children",
        "kos_search_subtree",
        "kos_search_facet",
        "kos_traverse_multi_hop",
        "kos_commit_attach",
    } == tool_names

    session_payload = {
        "source_client": "open_webui",
        "external_session_id": "owui-chat-auto-1",
        "title": "LLM 与知识图谱架构讨论",
        "content_text": "讨论大语言模型与知识图谱检索中的机器学习与信息安全架构",
        "turn_count": 4,
    }

    # Step 1: Model drills into ACM_CCS tree via list_children + search_subtree
    r_step1 = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session_payload,
            "step": 1,
            "max_steps": 4,
            "assistant_message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "kos_list_children",
                            "arguments": json.dumps({"node_id": "ccs:ROOT", "sort_by": "label", "limit": 15}),
                        },
                    },
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {
                            "name": "kos_search_subtree",
                            "arguments": json.dumps(
                                {"root_node_id": "ccs:ROOT", "query_text": "machine learning", "max_depth": 4, "limit": 5}
                            ),
                        },
                    },
                ],
            },
        },
    )
    assert r_step1.status_code == 200
    s1 = r_step1.json()
    assert s1["status"] == "continue"
    assert len(s1["tool_messages"]) == 2
    sub_data = json.loads(s1["tool_messages"][1]["content"])
    assert len(sub_data["matches"]) >= 1
    proc_node = sub_data["matches"][0]["node_id"]

    # Pick a real STANCE node from atlas
    stance_atlas = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False)
    stance_node = stance_atlas.sections[0].roots[0].node_id

    # Step 2: Model commits invalid depth=0 root first -> engine rejects and asks to self-correct
    r_step2 = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session_payload,
            "step": 2,
            "max_steps": 4,
            "assistant_message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_bad",
                        "type": "function",
                        "function": {
                            "name": "kos_commit_attach",
                            "arguments": json.dumps(
                                {
                                    "bindings": [
                                        {
                                            "facet_type": "PROCESS",
                                            "node_id": "ccs:ROOT",
                                            "reason": "词表总根，作为反例",
                                        }
                                    ],
                                    "rationale": "bad root",
                                }
                            ),
                        },
                    }
                ],
            },
        },
    )
    assert r_step2.status_code == 200
    s2 = r_step2.json()
    assert s2["status"] == "continue"
    assert "词表总根" in s2["tool_messages"][0]["content"]

    # Step 3: Model commits verified concrete nodes -> persisted with binding_source=auto_attach
    r_step3 = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session_payload,
            "step": 3,
            "max_steps": 4,
            "assistant_message": {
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
                                            "confidence": 0.93,
                                            "reason": "子树检索命中的机器学习过程节点，breadcrumb 与对话方法学一致",
                                        },
                                        {
                                            "facet_type": "STANCE",
                                            "node_id": stance_node,
                                            "confidence": 0.88,
                                            "reason": "对话以协作推理展开，匹配该认知姿态",
                                        },
                                    ],
                                    "rationale": "围绕机器学习过程与协作姿态挂载核心概念",
                                }
                            ),
                        },
                    }
                ],
            },
        },
    )
    assert r_step3.status_code == 200
    s3 = r_step3.json()
    assert s3["status"] == "committed"
    assert len(s3["result"]["applied_bindings"]) == 2
    assert all(b["binding_source"] == "auto_attach" for b in s3["result"]["applied_bindings"])
    assert s3["result"]["session"]["source_client"] == "open_webui"
    assert s3["result"]["session"]["external_session_id"] == "owui-chat-auto-1"

    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 4000

    # Verify DB III persistence and zero duplicate sessions
    sessions = bridge.list_sessions(source_client="open_webui")
    assert len(sessions) == 1
    assert len(sessions[0].mappings) == 2
    assert sessions[0].metadata.get("auto_attach") is True

    # A second auto-attach commit is a fresh mount, not an append.
    r_step4 = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session_payload,
            "step": 4,
            "max_steps": 4,
            "assistant_message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_remount",
                        "type": "function",
                        "function": {
                            "name": "kos_commit_attach",
                            "arguments": json.dumps(
                                {
                                    "bindings": [
                                        {
                                            "facet_type": "STANCE",
                                            "node_id": stance_node,
                                            "confidence": 0.86,
                                            "reason": "重新挂载后只保留当前模型确认的认知姿态，验证旧锚点被替换",
                                        }
                                    ],
                                    "rationale": "重新验证后仅保留当前分支的锚点",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            },
        },
    )
    assert r_step4.status_code == 200
    s4 = r_step4.json()
    assert s4["status"] == "committed"
    assert len(s4["result"]["applied_bindings"]) == 1
    remounted = bridge.get_session_by_external("open_webui", "owui-chat-auto-1")
    assert remounted is not None
    assert {m.node_id for m in remounted.mappings} == {stance_node}
    assert all(m.binding_source == "auto_attach" for m in remounted.mappings)


def test_auto_attach_step_json_content_fallback(env) -> None:
    ws, _, client = env
    stance_atlas = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False)
    stance_node = stance_atlas.sections[0].roots[0].node_id
    json_block = (
        "```json\n"
        + json.dumps(
            {
                "bindings": [
                    {
                        "facet_type": "STANCE",
                        "node_id": stance_node,
                        "confidence": 0.85,
                        "reason": "对话以验证性推理展开，匹配该认知姿态",
                    }
                ],
                "rationale": "JSON 块兜底提交",
            },
            ensure_ascii=False,
        )
        + "\n```"
    )

    session = {
        "source_client": "cli",
        "external_session_id": "json-fallback-1",
        "title": "JSON 回退测试",
        "content_text": "测试无原生 tool_calls 的小模型回退。",
    }

    # Step 1: a JSON-only model tries to commit straight from the pre-warmed pool -> rejected
    # so the analysis/drill-down phase gets a chance to check the breadcrumb (BUG-15).
    r_guard = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session,
            "step": 1,
            "max_steps": 3,
            "assistant_message": {"role": "assistant", "content": json_block},
        },
    )
    assert r_guard.status_code == 200
    guard_body = r_guard.json()
    assert guard_body["status"] == "continue"
    assert "不得在第 1 步直接挂载" in guard_body["tool_messages"][0]["content"]

    # Step 2: the same JSON block is accepted after the analysis turn
    r = client.post(
        "/v1/bridge/attach/auto/step",
        json={
            "session": session,
            "step": 2,
            "max_steps": 3,
            "assistant_message": {"role": "assistant", "content": json_block},
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "committed"
    assert len(body["result"]["applied_bindings"]) == 1
    assert body["result"]["applied_bindings"][0]["binding_source"] == "auto_attach"
    assert body["result"]["session"]["metadata"]["auto_attach_review"]


@pytest.mark.asyncio
async def test_run_auto_attach_direct_runner_and_missing_llm_guard(env) -> None:
    ws, bridge, client = env
    # Missing LLM config fails gracefully with clear actionable message
    r_no_cfg = client.post(
        "/v1/bridge/attach/auto",
        json={
            "session": {
                "source_client": "cli",
                "external_session_id": "direct-nocfg",
                "title": "无配置测试",
                "content_text": "test",
            },
            "query_text": "知识图谱",
            "mode": "bm25",
        },
    )
    assert r_no_cfg.status_code == 200
    assert r_no_cfg.json()["status"] == "failed"
    assert "未配置侧车 LLM" in r_no_cfg.json()["error"]

    # With injected llm_caller simulating 2-step tree navigation + commit
    stance_atlas = ws.get_taxonomy_atlas(facet="STANCE", include_l2=False)
    stance_node = stance_atlas.sections[0].roots[0].node_id
    calls = {"n": 0}

    async def fake_llm(messages, tools):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {
                            "name": "kos_search_subtree",
                            "arguments": json.dumps({"root_node_id": "ccs:ROOT", "query_text": "security", "max_depth": 3}),
                        },
                    }
                ],
            }
        # Extract matched node from tool message
        tool_out = json.loads(messages[-1]["content"])
        sec_node = tool_out["matches"][0]["node_id"]
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "t2",
                    "type": "function",
                    "function": {
                        "name": "kos_commit_attach",
                        "arguments": json.dumps(
                            {
                                "bindings": [
                                    {
                                        "facet_type": "PROCESS",
                                        "node_id": sec_node,
                                        "confidence": 0.91,
                                        "reason": "子树递归定位到安全过程节点，breadcrumb 与对话主题一致",
                                    },
                                    {
                                        "facet_type": "STANCE",
                                        "node_id": stance_node,
                                        "confidence": 0.87,
                                        "reason": "对话为防御性分析，匹配该认知姿态",
                                    },
                                ],
                                "rationale": "通过子树递归定位安全过程节点",
                            }
                        ),
                    },
                }
            ],
        }

    res = await run_auto_attach(
        ws,
        bridge,
        AutoAttachDirectRequest(
            session=SessionInput(
                source_client="cli",
                external_session_id="direct-runner-1",
                title="系统安全讨论",
                content_text="讨论计算机安全与访问控制架构",
            ),
            query_text="计算机安全与访问控制",
            mode="bm25",
            max_steps=4,
        ),
        llm_caller=fake_llm,
    )
    assert res.status == "committed"
    assert res.steps_used == 2
    assert res.result is not None
    assert len(res.result.applied_bindings) == 2
    assert len(res.trace_events) >= 3
