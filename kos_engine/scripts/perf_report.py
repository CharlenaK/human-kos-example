#!/usr/bin/env python3
"""IMPR-10: Human KOS performance baseline report with tiered regression thresholds.

The maintenance ledger tracks four latency families for the read-only L1 atlas:

* Chinese FTS5/BM25 retrieval (contract gate: P95 < 20 ms locally);
* LoD viewport pagination (hard cap of 5000 nodes per response);
* full-map viewport latency for the core atlas and for the mounted standard
  extension packs (catches the BUG-05 5546 ms and lcsh ORDER BY regressions);
* FEAT-17 hierarchical taxonomy navigation (list_children / search_subtree).

The FTS5 P95 gate itself is enforced by
tests/test_adapter_contract.py::test_fts5_chinese_bm25_p95_under_20ms; this report
warns at the same 20 ms locally and only fails well beyond it, so one slow
ARTIFACT query cannot turn a healthy run into a red build.

The optional ONNX multilingual-e5-small encoder is measured only when the model
is present and is deliberately soft-only: shared GitHub runners cannot reproduce
a desktop CPU latency, so a slow encode must never block a pull request.

Usage (from human_kos_example/kos_engine):

    uv run python scripts/perf_report.py --profile local
    uv run python scripts/perf_report.py --profile ci --github-annotations \
        --summary-out "$GITHUB_STEP_SUMMARY" --json-out perf_report.json

Exit codes: 0 when no metric fails, 1 when a hard threshold fails, 2 when the
L1 core database cannot be found.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

KOS_ENGINE_DIR = Path(__file__).resolve().parents[1]
_SRC_DIR = KOS_ENGINE_DIR / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from kos_engine.core.workspace import KosWorkspace  # noqa: E402

REPO_ROOT = KOS_ENGINE_DIR.parent
WORKSPACE_ROOT = REPO_ROOT.parent

FULL_BBOX: Tuple[float, float, float, float] = (0.0, 0.0, 10000.0, 10000.0)
VIEWPORT_LIMIT = 2500
LOD_HARD_CAP = 5000
VIEWPORT_PACKS_EXCLUDED = frozenset({"cn_rel"})  # alias bridge: no kos_nodes / no map points

FTS_QUERIES: Tuple[Tuple[str, str], ...] = (
    ("大语言模型与智能体系统", "PROCESS"),
    ("知识图谱构建与本体工程", "PROCESS"),
    ("认知心理学与哲学认识论", "DOMAIN"),
    ("青铜器与宋代瓷器美学", "ARTIFACT"),
    ("软件架构设计与项目管理", "ACTIVITY"),
    ("人工智能伦理与社会治理", "DOMAIN"),
    ("机器学习强化学习算法", "PROCESS"),
    ("建筑历史与文艺复兴雕塑", "ARTIFACT"),
    ("临床诊断与健康管理活动", "ACTIVITY"),
    ("批判性辩论与思想实验", "STANCE"),
)

ENCODE_QUERIES: Tuple[str, ...] = tuple(query for query, _ in FTS_QUERIES)


@dataclass(frozen=True)
class Threshold:
    """Soft warning and hard failure limits; None disables one tier."""

    warn: Optional[float] = None
    fail: Optional[float] = None
    unit: str = "ms"


PROFILES: Dict[str, Dict[str, Threshold]] = {
    "local": {
        "fts5_zh_bm25_p95": Threshold(warn=20.0, fail=30.0),
        "lod_t3_pagination_cap": Threshold(fail=float(LOD_HARD_CAP), unit="nodes"),
        "viewport_core_t1_med": Threshold(warn=150.0, fail=400.0),
        "viewport_core_t3_med": Threshold(warn=350.0, fail=700.0),
        "viewport_ext_t3_med": Threshold(warn=900.0, fail=1500.0),
        "taxonomy_list_children_p95": Threshold(warn=10.0, fail=40.0),
        "taxonomy_search_subtree_p95": Threshold(warn=40.0, fail=120.0),
        "onnx_encode_p95": Threshold(warn=20.0, fail=None),
    },
    "ci": {
        "fts5_zh_bm25_p95": Threshold(warn=35.0, fail=50.0),
        "lod_t3_pagination_cap": Threshold(fail=float(LOD_HARD_CAP), unit="nodes"),
        "viewport_core_t1_med": Threshold(warn=300.0, fail=800.0),
        "viewport_core_t3_med": Threshold(warn=700.0, fail=1500.0),
        "viewport_ext_t3_med": Threshold(warn=1500.0, fail=3000.0),
        "taxonomy_list_children_p95": Threshold(warn=25.0, fail=80.0),
        "taxonomy_search_subtree_p95": Threshold(warn=80.0, fail=200.0),
        "onnx_encode_p95": Threshold(warn=60.0, fail=None),
    },
}

LABELS: Dict[str, str] = {
    "fts5_zh_bm25_p95": "FTS5 Chinese BM25 (P95)",
    "lod_t3_pagination_cap": "LoD T3 pagination cap (limit=99999)",
    "viewport_core_t1_med": "Viewport full-map T1 (core, median)",
    "viewport_core_t3_med": "Viewport full-map T3 (core, median)",
    "viewport_ext_t3_med": "Viewport full-map T3 (core + ext, median)",
    "taxonomy_list_children_p95": "Taxonomy list_children (P95)",
    "taxonomy_search_subtree_p95": "Taxonomy search_subtree (depth=3, P95)",
    "onnx_encode_p95": "ONNX multilingual-e5-small encode (P95, soft-only)",
}


@dataclass
class Metric:
    key: str
    label: str
    value: Optional[float]
    unit: str
    warn: Optional[float]
    fail: Optional[float]
    status: str
    notes: str = ""
    median: Optional[float] = None
    p95: Optional[float] = None


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if abs(value) >= 100:
        return f"{value:.1f}"
    return f"{value:.2f}"


def _fmt_unit(value: Optional[float], unit: str) -> str:
    """Format a value with its unit; integer units never show decimals."""
    if value is None:
        return "n/a"
    if unit == "nodes":
        return f"{value:.0f} {unit}"
    return f"{_fmt(value)} {unit}"


def _calls_note(count: int, root: str) -> str:
    return f"{count} call{'s' if count != 1 else ''} under {root}"


def classify(value: Optional[float], threshold: Threshold) -> Tuple[str, str]:
    """Return (status, detail) for one measured value against its threshold."""
    if value is None:
        return "SKIP", ""
    if threshold.fail is not None and value > threshold.fail:
        return "FAIL", f"exceeds hard limit {_fmt(threshold.fail)} {threshold.unit}"
    if threshold.warn is not None and value > threshold.warn:
        return "WARN", f"exceeds soft warning {_fmt(threshold.warn)} {threshold.unit}"
    return "PASS", ""


def p95(samples: Sequence[float]) -> float:
    ordered = sorted(samples)
    if not ordered:
        raise ValueError("p95() needs at least one sample")
    index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return float(ordered[index])


def _metric(
    key: str,
    value: Optional[float],
    profile: str,
    *,
    notes: str = "",
    median: Optional[float] = None,
    sample_p95: Optional[float] = None,
    threshold: Optional[Threshold] = None,
) -> Metric:
    limit = threshold if threshold is not None else PROFILES[profile][key]
    status, detail = classify(value, limit)
    if detail:
        notes = f"{notes}; {detail}" if notes else detail
    return Metric(
        key=key,
        label=LABELS[key],
        value=value,
        unit=limit.unit,
        warn=limit.warn,
        fail=limit.fail,
        status=status,
        notes=notes,
        median=median,
        p95=sample_p95,
    )


def _timed(call: Callable[[], object], repeats: int) -> List[float]:
    samples: List[float] = []
    for _ in range(max(1, repeats)):
        started = time.perf_counter()
        call()
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples


def _bench_fts(ws: KosWorkspace, profile: str, rounds: int) -> Metric:
    for query, facet in FTS_QUERIES[:2]:
        ws.search_facet(query, facet, mode="bm25", top_k=10)
    samples: List[float] = []
    for _ in range(max(1, rounds)):
        for query, facet in FTS_QUERIES:
            started = time.perf_counter()
            ws.search_facet(query, facet, mode="bm25", top_k=10)
            samples.append((time.perf_counter() - started) * 1000.0)
    value = p95(samples)
    return _metric(
        "fts5_zh_bm25_p95",
        value,
        profile,
        notes=f"{len(samples)} queries",
        median=statistics.median(samples),
        sample_p95=value,
    )


def _bench_lod_cap(ws: KosWorkspace, profile: str) -> Metric:
    response = ws.query_viewport(FULL_BBOX, zoom_tier=3, limit=99999)
    return _metric(
        "lod_t3_pagination_cap",
        float(response.total_returned),
        profile,
        notes=f"truncated={response.truncated}",
    )


def _attach(ws: KosWorkspace, pack_ids: Sequence[str]) -> List[str]:
    attached: List[str] = []
    for pack_id in pack_ids:
        if pack_id in ws.active_packages:
            continue
        ws.attach_extension(pack_id)
        attached.append(pack_id)
    return attached


def _bench_viewport(
    ws: KosWorkspace,
    profile: str,
    key: str,
    *,
    tier: int,
    runs: int,
    packs: Sequence[str],
) -> Metric:
    attached = _attach(ws, packs)
    try:
        ws.query_viewport(FULL_BBOX, zoom_tier=tier, limit=VIEWPORT_LIMIT)
        samples = _timed(
            lambda: ws.query_viewport(FULL_BBOX, zoom_tier=tier, limit=VIEWPORT_LIMIT),
            runs,
        )
        response = ws.query_viewport(FULL_BBOX, zoom_tier=tier, limit=VIEWPORT_LIMIT)
    finally:
        for pack_id in reversed(attached):
            ws.detach_extension(pack_id)

    notes = f"{response.total_returned} nodes"
    if attached:
        notes = f"{len(attached)} packs ({','.join(sorted(attached))}), {notes}"
    return _metric(
        key,
        statistics.median(samples),
        profile,
        notes=notes,
        median=statistics.median(samples),
        sample_p95=p95(samples),
    )


def _pick_tree_root(ws: KosWorkspace) -> str:
    try:
        atlas = ws.get_taxonomy_atlas(facet="DOMAIN", include_l2=False)
    except Exception:  # pragma: no cover - defensive: report a skip instead of crashing
        return "ccs:ROOT"
    section = next((s for s in atlas.sections if s.source_id == "OA_TREE" and s.roots), None)
    if section is None:
        return "ccs:ROOT"
    root = next((r for r in section.roots if r.child_count > 0), section.roots[0])
    return root.node_id


def _bench_taxonomy(
    ws: KosWorkspace, profile: str, list_runs: int, subtree_runs: int
) -> List[Metric]:
    root = _pick_tree_root(ws)
    try:
        ws.list_children(root, limit=20)
        list_samples = _timed(lambda: ws.list_children(root, limit=20), list_runs)
        ws.search_subtree(root, query_text="machine learning", max_depth=3, limit=10)
        search_samples = _timed(
            lambda: ws.search_subtree(root, query_text="machine learning", max_depth=3, limit=10),
            subtree_runs,
        )
    except Exception as exc:  # pragma: no cover - surface as SKIP, never as a false pass
        note = f"{type(exc).__name__}: {exc}"
        return [
            _metric("taxonomy_list_children_p95", None, profile, notes=note),
            _metric("taxonomy_search_subtree_p95", None, profile, notes=note),
        ]

    list_p95 = p95(list_samples)
    search_p95 = p95(search_samples)
    return [
        _metric(
            "taxonomy_list_children_p95",
            list_p95,
            profile,
            notes=_calls_note(len(list_samples), root),
            median=statistics.median(list_samples),
            sample_p95=list_p95,
        ),
        _metric(
            "taxonomy_search_subtree_p95",
            search_p95,
            profile,
            notes=_calls_note(len(search_samples), root),
            median=statistics.median(search_samples),
            sample_p95=search_p95,
        ),
    ]


def _bench_onnx(ws: KosWorkspace, profile: str, rounds: int) -> Metric:
    encoder = ws.encoder
    if not encoder.available:
        return _metric(
            "onnx_encode_p95",
            None,
            profile,
            notes="model_dir not provided or model.onnx / tokenizer.json missing",
        )
    try:
        for query in ENCODE_QUERIES[:2]:
            encoder.encode_query(query)
        samples: List[float] = []
        for _ in range(max(1, rounds)):
            for query in ENCODE_QUERIES:
                started = time.perf_counter()
                encoder.encode_query(query)
                samples.append((time.perf_counter() - started) * 1000.0)
    except Exception as exc:  # pragma: no cover - ONNX runtime is environment-dependent
        return _metric("onnx_encode_p95", None, profile, notes=f"{type(exc).__name__}: {exc}")
    value = p95(samples)
    return _metric(
        "onnx_encode_p95",
        value,
        profile,
        notes=f"{len(samples)} queries (non-blocking)",
        median=statistics.median(samples),
        sample_p95=value,
    )


def _resolve_packs(ws: KosWorkspace, requested: str) -> List[str]:
    if requested == "none":
        return []
    if requested != "auto":
        return [item.strip() for item in requested.split(",") if item.strip()]
    return [p for p in ws.list_available_extensions() if p not in VIEWPORT_PACKS_EXCLUDED]


def _candidate_core_paths() -> List[Path]:
    env = os.environ.get("KOS_CORE_DB")
    if env:
        return [Path(env)]
    relatives = ("kos_build/release/human_kos_core.sqlite", "data/human_kos_core.sqlite")
    return [base / rel for base in (REPO_ROOT, WORKSPACE_ROOT) for rel in relatives]


def _default_core() -> Optional[Path]:
    return next((path for path in _candidate_core_paths() if path.is_file()), None)


def _default_ext_dir(core: Optional[Path]) -> Optional[Path]:
    env = os.environ.get("KOS_EXT_DIR")
    if env:
        return Path(env)
    if core is not None:
        sibling = core.parent / "human_kos_ext"
        if sibling.is_dir():
            return sibling
    return None


def _default_model_dir() -> Optional[Path]:
    env = os.environ.get("KOS_E5_MODEL_DIR")
    if env:
        return Path(env)
    candidate = WORKSPACE_ROOT / "Data Repository" / "_derived" / "models" / "multilingual-e5-small"
    return candidate if (candidate / "model.onnx").is_file() else None


def run_benchmarks(
    *,
    core: Path,
    ext_dir: Optional[Path] = None,
    model_dir: Optional[Path] = None,
    profile: str = "local",
    attach_packs: str = "auto",
    rounds: int = 3,
    viewport_runs: int = 5,
    taxonomy_runs: int = 10,
    subtree_runs: int = 5,
    encode_runs: int = 1,
) -> List[Metric]:
    """Measure every baseline family once and return the classified metrics."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile '{profile}'; expected one of {sorted(PROFILES)}")
    metrics: List[Metric] = []
    with KosWorkspace.open_workspace(core, ext_dir, model_dir=model_dir) as ws:
        metrics.append(_bench_fts(ws, profile, rounds))
        metrics.append(_bench_lod_cap(ws, profile))
        metrics.append(
            _bench_viewport(
                ws, profile, "viewport_core_t1_med", tier=1, runs=viewport_runs, packs=()
            )
        )
        metrics.append(
            _bench_viewport(
                ws, profile, "viewport_core_t3_med", tier=3, runs=viewport_runs, packs=()
            )
        )
        packs = _resolve_packs(ws, attach_packs)
        metrics.append(
            _bench_viewport(
                ws, profile, "viewport_ext_t3_med", tier=3, runs=viewport_runs, packs=packs
            )
        )
        metrics.extend(_bench_taxonomy(ws, profile, taxonomy_runs, subtree_runs))
        metrics.append(_bench_onnx(ws, profile, encode_runs))
    return metrics


def summarize(metrics: Sequence[Metric]) -> Dict[str, int]:
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for metric in metrics:
        counts[metric.status] = counts.get(metric.status, 0) + 1
    return counts


def render_markdown(metrics: Sequence[Metric], *, profile: str, attached_note: str = "") -> str:
    lines = [
        f"### Human KOS performance baseline ({profile} profile)",
        "",
        f"_Generated {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} by "
        "kos_engine/scripts/perf_report.py (IMPR-10)._",
        "",
        "| Metric | Value | Median | P95 | Soft Warn | Hard Fail | Status | Notes |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | :---: | :--- |",
    ]
    for metric in metrics:
        value = _fmt_unit(metric.value, metric.unit)
        warn = _fmt_unit(metric.warn, metric.unit)
        fail = _fmt_unit(metric.fail, metric.unit)
        lines.append(
            f"| {metric.label} | {value} | {_fmt(metric.median)} | {_fmt(metric.p95)} | "
            f"{warn} | {fail} | **{metric.status}** | {metric.notes} |"
        )
    counts = summarize(metrics)
    lines.extend(
        [
            "",
            f"**Result:** {counts['PASS']} PASS / {counts['WARN']} WARN / "
            f"{counts['FAIL']} FAIL / {counts['SKIP']} SKIP",
        ]
    )
    if attached_note:
        lines.extend(["", f"_{attached_note}_"])
    return "\n".join(lines) + "\n"


def _annotation_escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def emit_annotations(metrics: Sequence[Metric]) -> None:
    for metric in metrics:
        if metric.status not in ("WARN", "FAIL"):
            continue
        level = "warning" if metric.status == "WARN" else "error"
        message = f"{metric.label}: {_fmt(metric.value)} {metric.unit}"
        if metric.notes:
            message = f"{message} ({metric.notes})"
        print(f"::{level} title=Perf {metric.status} ({metric.key})::{_annotation_escape(message)}")


def build_payload(
    metrics: Sequence[Metric],
    *,
    profile: str,
    core: Path,
    ext_dir: Optional[Path],
    model_dir: Optional[Path],
    attached_note: str,
) -> Dict[str, object]:
    counts = summarize(metrics)
    return {
        "schema_version": "1.0.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": profile,
        "core": str(core),
        "ext_dir": str(ext_dir) if ext_dir else None,
        "model_dir": str(model_dir) if model_dir else None,
        "attached_note": attached_note,
        "summary": counts,
        "ok": counts["FAIL"] == 0,
        "metrics": [
            {
                "key": metric.key,
                "label": metric.label,
                "value": metric.value,
                "unit": metric.unit,
                "median": metric.median,
                "p95": metric.p95,
                "warn": metric.warn,
                "fail": metric.fail,
                "status": metric.status,
                "notes": metric.notes,
            }
            for metric in metrics
        ],
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Human KOS performance baseline report (IMPR-10).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--core", type=Path, default=None, help="L1 core SQLite (KOS_CORE_DB)")
    parser.add_argument("--ext-dir", type=Path, default=None, help="L1 extension pack directory")
    parser.add_argument(
        "--model-dir", type=Path, default=None, help="multilingual-e5-small ONNX folder"
    )
    parser.add_argument("--profile", choices=sorted(PROFILES), default="local")
    parser.add_argument(
        "--attach-packs",
        default="auto",
        help="'auto' (all standard packs present), 'none', or a comma-separated pack id list",
    )
    parser.add_argument(
        "--json-out", type=Path, default=None, help="write the machine-readable report"
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="append the Markdown table to this file (e.g. $GITHUB_STEP_SUMMARY)",
    )
    parser.add_argument(
        "--github-annotations",
        action="store_true",
        help="print ::warning:: / ::error:: workflow commands for WARN / FAIL rows",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="one iteration per metric (smoke test; not a baseline)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    core = args.core or _default_core()
    if core is None or not Path(core).is_file():
        print(
            "[perf_report] L1 core database not found; pass --core or set KOS_CORE_DB.",
            file=sys.stderr,
        )
        return 2

    ext_dir = args.ext_dir or _default_ext_dir(Path(core))
    model_dir = args.model_dir or _default_model_dir()
    iterations = {
        "rounds": 1 if args.quick else 3,
        "viewport_runs": 2 if args.quick else 5,
        "taxonomy_runs": 2 if args.quick else 10,
        "subtree_runs": 1 if args.quick else 5,
        "encode_runs": 1,
    }

    try:
        metrics = run_benchmarks(
            core=Path(core),
            ext_dir=ext_dir,
            model_dir=model_dir,
            profile=args.profile,
            attach_packs=args.attach_packs,
            **iterations,
        )
    except FileNotFoundError as exc:
        print(f"[perf_report] cannot open L1 data: {exc}", file=sys.stderr)
        return 2

    attached_note = ""
    for metric in metrics:
        if metric.key == "viewport_ext_t3_med":
            attached_note = metric.notes
            break

    report = render_markdown(metrics, profile=args.profile, attached_note=attached_note)
    print(report, end="")

    if args.github_annotations:
        emit_annotations(metrics)

    try:
        if args.json_out is not None:
            payload = build_payload(
                metrics,
                profile=args.profile,
                core=Path(core),
                ext_dir=ext_dir,
                model_dir=model_dir,
                attached_note=attached_note,
            )
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

        if args.summary_out is not None:
            args.summary_out.parent.mkdir(parents=True, exist_ok=True)
            with args.summary_out.open("a", encoding="utf-8") as handle:
                handle.write(report)
    except OSError as exc:
        print(f"[perf_report] cannot write report output: {exc}", file=sys.stderr)
        return 2

    counts = summarize(metrics)
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
