"""Autonomous five-facet `/attach` orchestrator (prepare/step host-LLM loop + direct OpenAI runner).

Keeps all prompts, taxonomy navigation tool schemas, L1 validation, and idempotent DB III writes
in one client-agnostic L2 orchestrator:
- Host-LLM mode (`prepare_auto_attach` + `execute_auto_attach_step`): clients such as Open WebUI
  or DSH run the LLM turn using their own configured model/credentials, completely outside the
  main conversation transcript (session-unrelated).
- Direct mode (`run_auto_attach`): kos-engine calls any OpenAI-compatible or local Ollama
  endpoint directly for CLI, automations, or standalone clients.

Security & integrity invariant (BUG-09): the LLM never chooses `source_client` or
`external_session_id`. The caller supplies authoritative session metadata and every committed
anchor is validated against L1 DB II via `confirm_attach()` with `binding_source="auto_attach"`.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from kos_engine.bridge.attach import confirm_attach, propose_attach
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.bridge.models import (
    AttachConfirmRequest,
    AutoAttachDirectRequest,
    AutoAttachDirectResponse,
    AutoAttachPrepareRequest,
    AutoAttachPrepareResponse,
    AutoAttachStepRequest,
    AutoAttachStepResponse,
    FacetBinding,
    SessionInput,
)
from kos_engine.core.models import ALL_FACETS, TaxonomyAtlasResponse
from kos_engine.core.workspace import KosWorkspace

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_SYSTEM_PROMPT = """你是 Human KOS 五维正交知识图谱的自主挂载器（Autonomous KOS Attacher）。
你的任务：阅读一段对话或查询主题，结合已提供的「5 分面初筛候选池」与「分类目录骨架（Taxonomy Atlas）」，
按需使用树形下钻/子树递归检索/单分面精确检索工具核实概念，**逐项核验语义后**再调用 `kos_commit_attach` 完成挂载。

硬性规则：
1. 五个分面物理正交：DOMAIN（领域学科）、ACTIVITY（人类活动/职业/技能）、PROCESS（计算与研究过程）、ARTIFACT（器物/材料/作品/历史分期）、STANCE（人机交互模式与认知姿态）。
2. 绝对不要编造 node_id，也不要跨分面填写 node_id；每个绑定项的 `facet_type` 与 `node_id` 必须严格来自工具或候选池返回的真实 L1 节点。
3. 优先选择具体、有信息量的概念节点（非 depth=0 词表总根节点）；每个相关分面选 1–2 个最贴切的锚点，总计通常 3–8 个；与话题确实无关的分面可以不选（宁缺毋滥）。
4. STANCE 分面总共只有 10 个节点，已在目录中全量列出，请直接从中选取最符合对话交互姿态的 1–2 个。
5. **初筛候选池只是检索起点，不得直接提交**：提交前必须逐一核验每个拟挂载锚点的 `breadcrumb_path` 是否与对话主题语义一致。同名不同义必须排除或下钻确认正确分支（例如 AAT 的 "Manga" 是非洲 Kanuri 样式，而 "manga" 才是日本漫画；两者标签都写作「曼加」）。初筛偏泛或来自零向量扩展包（AAT/LCSH/Glottolog/DILA）时，必须用 `kos_list_children`、`kos_search_subtree` 或 `kos_search_facet` 精钻至少 1 步。
6. 提交时每个 binding 必须填写 `reason`（一句话说明该节点的 breadcrumb 为何与对话语义一致）；缺失 `reason` 的提交会被校验退回。
7. 不要向用户提问、不要等待确认；必须在限定步数内完成核验并调用 `kos_commit_attach` 完成挂载。"""


def build_auto_attach_tools() -> List[Dict[str, Any]]:
    """Return OpenAI-compatible function tool schemas for the autonomous attach sidecar."""
    return [
        {
            "type": "function",
            "function": {
                "name": "kos_list_children",
                "description": (
                    "List direct children of a KOS node for top-down tree traversal or binary/range narrowing. "
                    "Each child includes child_count and is_leaf. Use mode='broader' for LCSH DAG nodes."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "node_id": {"type": "string", "description": "Parent node_id to expand"},
                        "mode": {"type": "string", "enum": ["auto", "parent_id", "broader"], "default": "auto"},
                        "sort_by": {
                            "type": "string",
                            "enum": ["info_content", "label", "node_id"],
                            "default": "info_content",
                        },
                        "label_min": {
                            "type": "string",
                            "description": "Optional lower bound for lexicographic range narrowing",
                        },
                        "label_max": {
                            "type": "string",
                            "description": "Optional upper bound for lexicographic range narrowing",
                        },
                        "offset": {"type": "integer", "default": 0},
                        "limit": {"type": "integer", "default": 30},
                    },
                    "required": ["node_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "kos_search_subtree",
                "description": (
                    "Bounded recursive BFS search inside a taxonomy branch. Efficient for drilling multiple "
                    "levels in one step or scanning leaf nodes (leaves_only=true)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "root_node_id": {"type": "string", "description": "Branch root node_id"},
                        "query_text": {
                            "type": "string",
                            "description": "Optional Chinese/English keywords to filter descendants",
                        },
                        "mode": {"type": "string", "enum": ["auto", "parent_id", "broader"], "default": "auto"},
                        "max_depth": {"type": "integer", "default": 3, "minimum": 1, "maximum": 6},
                        "leaves_only": {"type": "boolean", "default": False},
                        "limit": {"type": "integer", "default": 20},
                    },
                    "required": ["root_node_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "kos_search_facet",
                "description": "Search strictly inside one orthogonal KOS facet using hybrid/bm25/vector retrieval.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query_text": {"type": "string"},
                        "facet": {"type": "string", "enum": list(ALL_FACETS)},
                        "mode": {"type": "string", "enum": ["hybrid", "bm25", "vector"], "default": "hybrid"},
                        "top_k": {"type": "integer", "default": 8},
                    },
                    "required": ["query_text", "facet"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "kos_traverse_multi_hop",
                "description": "Explore 1-2 hop positive semantic/co-occurrence neighbors around known seed node_ids.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "seed_node_ids": {"type": "array", "items": {"type": "string"}},
                        "max_hops": {"type": "integer", "default": 1, "minimum": 1, "maximum": 2},
                        "max_nodes": {"type": "integer", "default": 20},
                    },
                    "required": ["seed_node_ids"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "kos_commit_attach",
                "description": (
                    "Commit the final selected 5-facet anchor bindings to DB III. "
                    "Call this only after verifying each node's breadcrumb against the conversation "
                    "(the first step cannot commit; every binding needs a `reason`)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "bindings": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "facet_type": {"type": "string", "enum": list(ALL_FACETS)},
                                    "node_id": {"type": "string"},
                                    "pack_id": {"type": "string", "default": "core"},
                                    "confidence": {"type": "number", "default": 0.9},
                                    "reason": {
                                        "type": "string",
                                        "description": (
                                            "Required: why this node's breadcrumb matches the conversation. "
                                            "Use it to state that a same-label homonym (e.g. AAT African 'Manga' "
                                            "vs comics 'manga') was checked and ruled out."
                                        ),
                                    },
                                },
                                "required": ["facet_type", "node_id", "reason"],
                            },
                        },
                        "rationale": {
                            "type": "string",
                            "description": "One-sentence Chinese summary of why these anchors fit.",
                        },
                    },
                    "required": ["bindings"],
                },
            },
        },
    ]


def _fmt_label(zh: Optional[str], en: Optional[str], nid: str) -> str:
    if zh and en and zh.strip().lower() != en.strip().lower():
        return f"{zh} / {en}"
    return zh or en or nid


def _format_atlas_compact(atlas: TaxonomyAtlasResponse) -> str:
    lines: List[str] = ["## 分类目录骨架（Taxonomy Atlas，按拓扑分流）"]
    for sec in atlas.sections:
        emb_tag = "含向量" if sec.has_embeddings else "0向量"
        lines.append(
            f"### [{sec.facet_type}] {sec.pack_id}/{sec.source_id} "
            f"({sec.topology}, {sec.total_nodes}节点, d≤{sec.max_depth}, {emb_tag})"
        )
        lines.append(f"- 策略提示：{sec.navigation_hint}")
        if sec.topology == "small_enum":
            items = [
                f"`{n.node_id}` {_fmt_label(n.canonical_label_zh, n.canonical_label_en, n.node_id)}"
                for n in sec.roots
            ]
            lines.append("- 全部节点：" + "；".join(items))
        elif sec.topology in ("flat_pool", "broader_dag"):
            roots_str = ", ".join(
                f"`{n.node_id}`({_fmt_label(n.canonical_label_zh, n.canonical_label_en, n.node_id)})"
                for n in sec.roots
            )
            if roots_str:
                lines.append(f"- 锚点：{roots_str}")
        else:
            for r in sec.roots[:8]:
                r_lbl = _fmt_label(r.canonical_label_zh, r.canonical_label_en, r.node_id)
                if r.children:
                    l1_str = " | ".join(
                        f"`{c.node_id}` {_fmt_label(c.canonical_label_zh, c.canonical_label_en, c.node_id)}({c.child_count})"
                        for c in r.children[:10]
                    )
                    lines.append(f"- `{r.node_id}` **{r_lbl}** → {l1_str}")
                else:
                    lines.append(f"- `{r.node_id}` **{r_lbl}** (children={r.child_count})")
    return "\n".join(lines)


def prepare_auto_attach(
    ws: KosWorkspace,
    req: AutoAttachPrepareRequest,
) -> AutoAttachPrepareResponse:
    """Pre-warm 5-facet hybrid recall + compact taxonomy atlas and return ready-to-run LLM messages & tools."""
    proposal = propose_attach(
        ws,
        query_text=req.query_text,
        mode=req.mode,
        top_k_per_facet=req.top_k_per_facet,
        ext_packs=req.ext_packs,
        use_cn_alias_bridge=req.use_cn_alias_bridge,
    )
    atlas = ws.get_taxonomy_atlas(
        ext_packs=req.ext_packs,
        max_l1_per_root=10,
        max_l2_per_l1=4,
        include_l2=req.include_l2_atlas,
    )

    cand_lines: List[str] = ["## 五维正交初筛候选池（Hybrid/BM25 预热）"]
    counts: Dict[str, int] = {}
    # Same-label collisions inside one candidate pool are exactly where homonyms go wrong
    # (AAT "Manga" = African style vs "manga" = Japanese comics). Mark them in the prompt so
    # the model is told to compare breadcrumbs instead of trusting the label.
    label_index: Dict[str, List[str]] = {}
    for facet in ALL_FACETS:
        for c in proposal.candidates_by_facet.get(facet, []):
            for raw in (c.canonical_label_zh, c.canonical_label_en):
                label = (raw or "").strip().lower()
                if label:
                    label_index.setdefault(label, []).append(c.node_id)
    for facet in ALL_FACETS:
        cands = proposal.candidates_by_facet.get(facet, [])
        counts[facet] = len(cands)
        cand_lines.append(f"### {facet} ({len(cands)})")
        if not cands:
            cand_lines.append("- （初筛无命中，可用目录骨架下钻或换词检索）")
        for c in cands:
            lbl = _fmt_label(c.canonical_label_zh, c.canonical_label_en, c.node_id)
            dup_ids = sorted(
                {
                    nid
                    for raw in (c.canonical_label_zh, c.canonical_label_en)
                    for nid in label_index.get((raw or "").strip().lower(), [])
                    if nid != c.node_id
                }
            )
            dup_note = f" ⚠同名候选：{', '.join(dup_ids)}（务必核对 breadcrumb）" if dup_ids else ""
            cand_lines.append(
                f"- `{c.node_id}` [pack={c.pack_id}] **{lbl}** | {c.breadcrumb_path} (IC={c.info_content:.2f}){dup_note}"
            )

    excerpt = req.query_text.strip()[:3000]
    user_prompt = "\n\n".join(
        [
            f"## 待挂载对话内容 / 主题\n{excerpt}",
            "\n".join(cand_lines),
            _format_atlas_compact(atlas),
            (
                f"步数上限：{req.max_steps} 步。初筛候选只是起点：请先核验 breadcrumb 与同名概念"
                "（必要时树形下钻 1–2 步），再调用 `kos_commit_attach`，并为每个 binding 填写 `reason`。"
                "第 1 步直接提交会被退回。"
            ),
        ]
    )
    total_cands = sum(counts.values())
    trace = f"初筛完成：5 分面 {total_cands} 个候选 + {len(atlas.sections)} 个分类目录骨架（{req.mode}）"
    return AutoAttachPrepareResponse(
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        tools=build_auto_attach_tools(),
        prewarm_counts=counts,
        trace_event=trace,
        license_boundary=proposal.license_boundary,
    )


def _parse_tool_args(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _extract_json_bindings_from_text(content: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Fallback extractor when a model replies with JSON text instead of invoking kos_commit_attach."""
    if not content:
        return [], None
    candidates: List[str] = [m.group(1) for m in _JSON_FENCE_RE.finditer(content)]
    stripped = content.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    else:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if 0 <= start < end:
            candidates.append(stripped[start : end + 1])
    for blob in candidates:
        try:
            obj = json.loads(blob)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("bindings"), list):
            return [b for b in obj["bindings"] if isinstance(b, dict)], obj.get("rationale")
    return [], None


def _validate_candidate_bindings(
    ws: KosWorkspace,
    raw_bindings: Sequence[Dict[str, Any]],
) -> Tuple[List[FacetBinding], List[str]]:
    """Verify candidate bindings against L1 DB II; returns (valid_bindings, errors)."""
    valid: List[FacetBinding] = []
    errors: List[str] = []
    seen: set[Tuple[str, str]] = set()

    for item in raw_bindings:
        facet = str(item.get("facet_type") or "").strip().upper()
        nid = str(item.get("node_id") or "").strip()
        pack_id = str(item.get("pack_id") or "core").strip() or "core"
        try:
            conf = float(item.get("confidence", 0.9))
        except Exception:
            conf = 0.9
        conf = max(0.0, min(1.0, conf))
        reason = str(item.get("reason") or "").strip()

        if facet not in ALL_FACETS:
            errors.append(f"非法分面 '{facet}'（node_id={nid}）")
            continue
        if not nid:
            errors.append("存在空 node_id")
            continue
        if pack_id != "core":
            try:
                ws.attach_extension(pack_id)
            except Exception as exc:
                errors.append(f"无法挂载扩展包 '{pack_id}': {exc}")
                continue
        node = ws.get_node(nid)
        if node is None:
            errors.append(f"L1 中不存在节点 '{nid}'")
            continue
        actual_facet = str(node["facet_type"])
        if actual_facet != facet:
            errors.append(f"节点 '{nid}' 属于 {actual_facet} 而非 {facet}")
            continue
        if bool(node.get("is_root", 0)) and int(node.get("depth", 0)) == 0:
            errors.append(f"节点 '{nid}' 是 depth=0 词表总根，请选择更具体的概念节点")
            continue
        # Every committed anchor must carry the model's semantic check. Without it the
        # "initial candidate pool" would be committed verbatim — the failure mode where a
        # label match ("曼加") is accepted without looking at its breadcrumb.
        if not reason:
            errors.append(f"节点 '{nid}' 缺少 reason：必须先核验 breadcrumb 与同名概念，再提交")
            continue
        key = (actual_facet, nid)
        if key in seen:
            continue
        seen.add(key)
        lbl = str(node.get("canonical_label_zh") or node.get("canonical_label_en") or nid)
        valid.append(
            FacetBinding(
                facet_type=actual_facet,  # type: ignore[arg-type]
                node_id=nid,
                pack_id=str(node.get("pack_id", pack_id)),
                canonical_label=lbl,
                breadcrumb_path=str(node.get("breadcrumb_path") or ""),
                confidence=conf,
                binding_source="auto_attach",
                review_reason=reason[:400],
            )
        )
    return valid, errors


def _commit_validated(
    ws: KosWorkspace,
    bridge_db: PersonalBridgeDB,
    session: SessionInput,
    valid_bindings: List[FacetBinding],
    rationale: Optional[str],
    step: int,
    dry_run: bool,
    trace_events: List[str],
) -> AutoAttachStepResponse:
    summary_labels = "、".join(f"{b.facet_type}:{b.canonical_label}" for b in valid_bindings[:6])
    if len(valid_bindings) > 6:
        summary_labels += f" 等 {len(valid_bindings)} 项"
    if dry_run:
        trace_events.append(f"自主挂载演练完成（dry_run）：{len(valid_bindings)} 个锚点（{summary_labels}）")
        return AutoAttachStepResponse(
            status="committed",
            trace_events=trace_events,
            planned_bindings=valid_bindings,
            rationale=rationale,
        )
    meta = dict(session.metadata or {})
    meta["auto_attach"] = True
    meta["auto_attach_steps"] = step
    if rationale:
        meta["auto_attach_rationale"] = rationale[:400]
    reviews = {b.node_id: b.review_reason for b in valid_bindings if b.review_reason}
    if reviews:
        # Audit trail: what the model claimed it checked for each anchor before committing.
        meta["auto_attach_review"] = reviews
    enriched_session = session.model_copy(update={"metadata": meta})
    confirm_res = confirm_attach(
        ws,
        bridge_db,
        AttachConfirmRequest(session=enriched_session, bindings=valid_bindings),
        replace_existing=True,
    )
    trace_events.append(
        f"已自动挂载 {len(confirm_res.applied_bindings)} 个五维锚点至 DB III（{summary_labels}）"
    )
    return AutoAttachStepResponse(
        status="committed",
        trace_events=trace_events,
        result=confirm_res,
        planned_bindings=confirm_res.applied_bindings,
        rationale=rationale,
    )


def _run_read_tool(
    ws: KosWorkspace,
    name: str,
    args: Dict[str, Any],
    default_ext_packs: Optional[Sequence[str]],
) -> Tuple[str, str]:
    """Execute one read-only navigation/retrieval tool in-process; returns (json_result, trace_line)."""
    if name == "kos_list_children":
        nid = str(args.get("node_id") or "").strip()
        res = ws.list_children(
            nid,
            mode=args.get("mode", "auto"),
            sort_by=args.get("sort_by", "info_content"),
            label_min=args.get("label_min"),
            label_max=args.get("label_max"),
            offset=int(args.get("offset", 0) or 0),
            limit=int(args.get("limit", 30) or 30),
            ext_packs=default_ext_packs,
        )
        compact = {
            "parent": {
                "node_id": res.parent_node.node_id,
                "label": _fmt_label(
                    res.parent_node.canonical_label_zh,
                    res.parent_node.canonical_label_en,
                    res.parent_node.node_id,
                ),
                "facet_type": res.parent_node.facet_type,
            },
            "effective_mode": res.effective_mode,
            "total_children": res.total_children,
            "has_more": res.has_more,
            "children": [
                {
                    "node_id": c.node_id,
                    "facet_type": c.facet_type,
                    "pack_id": c.pack_id,
                    "label": _fmt_label(c.canonical_label_zh, c.canonical_label_en, c.node_id),
                    "child_count": c.child_count,
                    "is_leaf": c.is_leaf,
                    "info_content": round(c.info_content, 2),
                }
                for c in res.children
            ],
        }
        return json.dumps(compact, ensure_ascii=False), f"逐层下钻 `{nid}` → {len(res.children)}/{res.total_children} 个子节点"

    if name == "kos_search_subtree":
        root_id = str(args.get("root_node_id") or "").strip()
        q = args.get("query_text")
        res = ws.search_subtree(
            root_id,
            query_text=q,
            mode=args.get("mode", "auto"),
            max_depth=int(args.get("max_depth", 3) or 3),
            leaves_only=bool(args.get("leaves_only", False)),
            limit=int(args.get("limit", 20) or 20),
            ext_packs=default_ext_packs,
        )
        compact = {
            "root_node_id": root_id,
            "visited_count": res.visited_count,
            "truncated": res.truncated,
            "matches": [
                {
                    "node_id": m.node.node_id,
                    "facet_type": m.node.facet_type,
                    "pack_id": m.node.pack_id,
                    "label": _fmt_label(m.node.canonical_label_zh, m.node.canonical_label_en, m.node.node_id),
                    "breadcrumb": m.node.breadcrumb_path,
                    "relative_depth": m.relative_depth,
                    "is_leaf": m.node.is_leaf,
                    "score": m.match_score,
                }
                for m in res.matches
            ],
        }
        q_note = f"({q})" if q else "(叶子扫描)"
        return json.dumps(compact, ensure_ascii=False), f"子树递归 `{root_id}` {q_note} → 命中 {len(res.matches)} 项"

    if name == "kos_search_facet":
        facet = str(args.get("facet") or "").upper()
        q = str(args.get("query_text") or "")
        mode = args.get("mode", "hybrid")
        cands = ws.search_facet(
            query_text=q,
            facet=facet,  # type: ignore[arg-type]
            mode=mode,
            top_k=int(args.get("top_k", 8) or 8),
            ext_packs=default_ext_packs,
        )
        compact = {
            "facet": facet,
            "candidates": [
                {
                    "node_id": c.node_id,
                    "facet_type": c.facet_type,
                    "pack_id": c.pack_id,
                    "label": _fmt_label(c.canonical_label_zh, c.canonical_label_en, c.node_id),
                    "breadcrumb": c.breadcrumb_path,
                    "info_content": round(c.info_content, 2),
                }
                for c in cands
            ],
        }
        return json.dumps(compact, ensure_ascii=False), f"单分面检索 {facet}「{q[:24]}」→ {len(cands)} 项"

    if name == "kos_traverse_multi_hop":
        seeds = [str(s) for s in (args.get("seed_node_ids") or []) if s]
        sg = ws.traverse_multi_hop(
            seed_node_ids=seeds,
            max_hops=int(args.get("max_hops", 1) or 1),
            max_nodes=int(args.get("max_nodes", 20) or 20),
            ext_packs=default_ext_packs,
        )
        compact = {
            "nodes": [
                {
                    "node_id": n.node_id,
                    "facet_type": n.facet_type,
                    "pack_id": n.pack_id,
                    "label": _fmt_label(n.canonical_label_zh, n.canonical_label_en, n.node_id),
                    "hop": n.hop,
                }
                for n in sg.nodes
            ]
        }
        return json.dumps(compact, ensure_ascii=False), f"沿边展开 {len(seeds)} 种子 → {len(sg.nodes)} 节点"

    return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False), f"忽略未知工具 {name}"


def execute_auto_attach_step(
    ws: KosWorkspace,
    bridge_db: PersonalBridgeDB,
    req: AutoAttachStepRequest,
) -> AutoAttachStepResponse:
    """Process one LLM assistant turn: run navigation tools or validate & commit final bindings."""
    msg = req.assistant_message or {}
    tool_calls = msg.get("tool_calls") or []
    content = str(msg.get("content") or "")
    trace_events: List[str] = []
    tool_messages: List[Dict[str, Any]] = []

    commit_call = None
    read_calls = []
    for tc in tool_calls:
        fn = tc.get("function") or {}
        name = str(fn.get("name") or tc.get("name") or "")
        if name == "kos_commit_attach":
            commit_call = tc
        else:
            read_calls.append(tc)

    if commit_call is not None:
        # Phase guard: the automatically pre-warmed candidate pool must not be committed
        # verbatim on the first turn. One analysis/drill-down turn has to happen first so
        # the model actually compares breadcrumbs (and catches same-label homonyms).
        if req.step == 1 and req.max_steps > 1:
            hint = (
                "初筛候选池只是检索起点，不得在第 1 步直接挂载：请先逐一核验拟挂载锚点的 "
                "breadcrumb 与同名概念（必要时用 kos_list_children / kos_search_subtree / "
                "kos_search_facet 下钻），再调用 kos_commit_attach，并为每个 binding 填写 reason。"
            )
            trace_events.append("初筛候选直接提交被退回（要求先做语义核验）")
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(commit_call.get("id") or f"call_commit_{req.step}"),
                    "name": "kos_commit_attach",
                    "content": json.dumps({"ok": False, "errors": [hint], "hint": hint}, ensure_ascii=False),
                }
            )
            return AutoAttachStepResponse(
                status="continue",
                tool_messages=tool_messages,
                trace_events=trace_events,
            )
        fn = commit_call.get("function") or {}
        args = _parse_tool_args(fn.get("arguments") or commit_call.get("arguments"))
        raw_bindings = args.get("bindings") or []
        rationale = str(args.get("rationale") or "").strip() or None
        valid, errors = _validate_candidate_bindings(ws, raw_bindings)
        if valid and (not errors or req.step >= req.max_steps):
            return _commit_validated(
                ws, bridge_db, req.session, valid, rationale, req.step, req.dry_run, trace_events
            )
        if req.step < req.max_steps:
            err_msg = "校验未通过，请修正后重新调用 kos_commit_attach：" + "；".join(errors or ["未提供有效节点"])
            trace_events.append(f"校验退回修正（{len(errors)} 处）")
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(commit_call.get("id") or f"call_commit_{req.step}"),
                    "name": "kos_commit_attach",
                    "content": json.dumps({"ok": False, "errors": errors, "hint": err_msg}, ensure_ascii=False),
                }
            )
            return AutoAttachStepResponse(
                status="continue",
                tool_messages=tool_messages,
                trace_events=trace_events,
            )
        return AutoAttachStepResponse(
            status="failed",
            trace_events=trace_events,
            error="自主挂载校验失败：" + "；".join(errors or ["无有效绑定"]),
        )

    if read_calls:
        for idx, tc in enumerate(read_calls):
            fn = tc.get("function") or {}
            name = str(fn.get("name") or tc.get("name") or "")
            call_id = str(tc.get("id") or f"call_{req.step}_{idx}")
            args = _parse_tool_args(fn.get("arguments") or tc.get("arguments"))
            try:
                out_json, trace = _run_read_tool(ws, name, args, req.ext_packs)
            except Exception as exc:
                out_json = json.dumps({"error": str(exc)}, ensure_ascii=False)
                trace = f"检索工具 {name} 异常：{str(exc)[:80]}"
            trace_events.append(trace)
            if req.step >= req.max_steps - 1:
                out_json = out_json + "\n[提示：这是最后一步，请立即调用 kos_commit_attach 提交最终锚点]"
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": out_json,
                }
            )
        if req.step >= req.max_steps:
            return AutoAttachStepResponse(
                status="failed",
                tool_messages=tool_messages,
                trace_events=trace_events,
                error=f"达到最大步数 ({req.max_steps}) 仍未调用 kos_commit_attach。",
            )
        return AutoAttachStepResponse(
            status="continue",
            tool_messages=tool_messages,
            trace_events=trace_events,
        )

    raw_bindings, rationale = _extract_json_bindings_from_text(content)
    if raw_bindings:
        if req.step == 1 and req.max_steps > 1:
            hint = (
                "初筛候选池只是检索起点，不得在第 1 步直接挂载：请先核验 breadcrumb 与同名概念"
                "（必要时下钻），再输出带 reason 的绑定。"
            )
            trace_events.append("初筛候选（JSON 形式）直接提交被退回（要求先做语义核验）")
            return AutoAttachStepResponse(
                status="continue",
                tool_messages=[{"role": "user", "content": hint}],
                trace_events=trace_events,
            )
        valid, errors = _validate_candidate_bindings(ws, raw_bindings)
        if valid:
            return _commit_validated(
                ws, bridge_db, req.session, valid, rationale, req.step, req.dry_run, trace_events
            )
        return AutoAttachStepResponse(
            status="failed",
            trace_events=trace_events,
            error="解析 JSON 绑定后校验失败：" + "；".join(errors),
        )

    return AutoAttachStepResponse(
        status="failed",
        trace_events=trace_events,
        error="模型未调用 kos_commit_attach，也未输出可解析的 JSON 绑定。",
    )


async def _call_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    timeout: float,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = f"{url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.1,
        "stream": False,
    }
    if http_client is not None:
        resp = await http_client.post(url, headers=headers, json=payload)
    else:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("LLM returned empty choices")
    return choices[0].get("message") or {}


async def run_auto_attach(
    ws: KosWorkspace,
    bridge_db: PersonalBridgeDB,
    req: AutoAttachDirectRequest,
    *,
    llm_caller: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Awaitable[Dict[str, Any]]]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> AutoAttachDirectResponse:
    """Execute the full autonomous attach loop server-side via OpenAI-compatible/Ollama LLM or injected caller."""
    t0 = time.perf_counter()
    prep = prepare_auto_attach(
        ws,
        AutoAttachPrepareRequest(
            query_text=req.query_text,
            mode=req.mode,
            top_k_per_facet=req.top_k_per_facet,
            ext_packs=req.ext_packs,
            use_cn_alias_bridge=req.use_cn_alias_bridge,
            max_steps=req.max_steps,
            include_l2_atlas=req.include_l2_atlas,
        ),
    )
    messages = list(prep.messages)
    tools = prep.tools
    all_traces: List[str] = [prep.trace_event]

    base_url = (req.llm_base_url or os.environ.get("KOS_AUTO_ATTACH_LLM_URL") or "").strip()
    api_key = (req.llm_api_key or os.environ.get("KOS_AUTO_ATTACH_LLM_KEY") or "").strip()
    model = (req.llm_model or os.environ.get("KOS_AUTO_ATTACH_LLM_MODEL") or "").strip()

    if llm_caller is None and (not base_url or not model):
        return AutoAttachDirectResponse(
            status="failed",
            steps_used=0,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
            trace_events=all_traces,
            error=(
                "未配置侧车 LLM：请传入 llm_base_url + llm_model（或设置环境变量 "
                "KOS_AUTO_ATTACH_LLM_URL / KOS_AUTO_ATTACH_LLM_MODEL），或由宿主适配器走 "
                "/v1/bridge/attach/auto/prepare + /step 回调模式。"
            ),
        )

    for step in range(1, req.max_steps + 1):
        try:
            if llm_caller is not None:
                assistant_msg = await llm_caller(messages, tools)
            else:
                assistant_msg = await _call_openai_compatible(
                    base_url, api_key, model, messages, tools, req.llm_timeout_seconds, http_client=http_client
                )
        except Exception as exc:
            return AutoAttachDirectResponse(
                status="failed",
                steps_used=step,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                trace_events=all_traces,
                error=f"第 {step} 步调用侧车 LLM 失败：{exc}",
            )

        messages.append(assistant_msg)
        step_res = execute_auto_attach_step(
            ws,
            bridge_db,
            AutoAttachStepRequest(
                session=req.session,
                assistant_message=assistant_msg,
                step=step,
                max_steps=req.max_steps,
                ext_packs=req.ext_packs,
                dry_run=req.dry_run,
            ),
        )
        all_traces.extend(step_res.trace_events)
        if step_res.status == "committed":
            return AutoAttachDirectResponse(
                status="committed",
                steps_used=step,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                trace_events=all_traces,
                result=step_res.result,
                planned_bindings=step_res.planned_bindings,
                rationale=step_res.rationale,
            )
        if step_res.status == "failed":
            return AutoAttachDirectResponse(
                status="failed",
                steps_used=step,
                elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                trace_events=all_traces,
                error=step_res.error,
            )
        messages.extend(step_res.tool_messages)

    return AutoAttachDirectResponse(
        status="failed",
        steps_used=req.max_steps,
        elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
        trace_events=all_traces,
        error=f"在 {req.max_steps} 步内未完成挂载。",
    )
