"""Tests for IMPR-10: scripts/perf_report.py baseline classification and wiring."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

KOS_ENGINE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = KOS_ENGINE_DIR.parent

L1_CORE = Path(
    os.environ.get("KOS_CORE_DB")
    or next(
        (
            str(base / relative)
            for base in (REPO_ROOT, REPO_ROOT.parent)
            for relative in (
                "kos_build/release/human_kos_core.sqlite",
                "data/human_kos_core.sqlite",
            )
            if (base / relative).is_file()
        ),
        str(REPO_ROOT / "data" / "human_kos_core.sqlite"),
    )
)
L1_EXT_DIR = Path(os.environ.get("KOS_EXT_DIR") or (L1_CORE.parent / "human_kos_ext"))

SCRIPT = KOS_ENGINE_DIR / "scripts" / "perf_report.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("perf_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


perf = _load_module()


def test_classify_uses_two_tiers_and_handles_soft_only_metrics() -> None:
    hard = perf.Threshold(warn=10.0, fail=20.0)
    assert perf.classify(9.9, hard) == ("PASS", "")
    status, detail = perf.classify(15.0, hard)
    assert status == "WARN" and "soft warning" in detail
    status, detail = perf.classify(25.0, hard)
    assert status == "FAIL" and "hard limit" in detail

    # Soft-only metrics (the ONNX encoder) may warn but must never fail.
    soft = perf.Threshold(warn=10.0, fail=None)
    assert perf.classify(1000.0, soft)[0] == "WARN"
    # A missing measurement is a skip, never a pass.
    assert perf.classify(None, hard) == ("SKIP", "")


def test_p95_index_matches_the_contract_test_convention() -> None:
    samples = [float(value) for value in range(1, 31)]
    # ceil(30 * 0.95) - 1 = 28 -> the 29th smallest sample.
    assert perf.p95(samples) == 29.0
    assert perf.p95([7.5]) == 7.5


def test_render_markdown_reports_statuses_and_integer_node_cap() -> None:
    metrics = [
        perf.Metric("fts5_zh_bm25_p95", "FTS", 4.0, "ms", 20.0, 30.0, "PASS", "30 queries"),
        perf.Metric(
            "lod_t3_pagination_cap",
            "LoD",
            5000.0,
            "nodes",
            None,
            5000.0,
            "PASS",
            "truncated=True",
        ),
        perf.Metric("onnx_encode_p95", "ONNX", None, "ms", 20.0, None, "SKIP", "no model"),
        perf.Metric("taxonomy_list_children_p95", "Children", 99.0, "ms", 10.0, 40.0, "FAIL"),
    ]
    report = perf.render_markdown(metrics, profile="local", attached_note="9 packs")
    assert "| 5000 nodes |" in report
    assert "n/a" in report
    assert "**SKIP**" in report
    assert "**FAIL**" in report
    assert "2 PASS / 0 WARN / 1 FAIL / 1 SKIP" in report
    assert "_9 packs_" in report


def test_build_payload_marks_failures() -> None:
    metrics = [
        perf.Metric("fts5_zh_bm25_p95", "FTS", 1.0, "ms", 20.0, 30.0, "PASS"),
        perf.Metric("viewport_core_t3_med", "T3", 999.0, "ms", 350.0, 700.0, "FAIL"),
    ]
    payload = perf.build_payload(
        metrics,
        profile="ci",
        core=Path("core.sqlite"),
        ext_dir=None,
        model_dir=None,
        attached_note="",
    )
    assert payload["ok"] is False
    assert payload["summary"] == {"PASS": 1, "WARN": 0, "FAIL": 1, "SKIP": 0}
    assert payload["metrics"][1]["status"] == "FAIL"


@pytest.mark.skipif(not L1_CORE.is_file(), reason="L1 core database not found")
def test_run_benchmarks_smoke_on_local_l1() -> None:
    metrics = perf.run_benchmarks(
        core=L1_CORE,
        ext_dir=L1_EXT_DIR if L1_EXT_DIR.is_dir() else None,
        model_dir=None,
        profile="local",
        attach_packs="auto",
        rounds=1,
        viewport_runs=2,
        taxonomy_runs=2,
        subtree_runs=1,
        encode_runs=1,
    )
    keys = [metric.key for metric in metrics]
    assert keys == [
        "fts5_zh_bm25_p95",
        "lod_t3_pagination_cap",
        "viewport_core_t1_med",
        "viewport_core_t3_med",
        "viewport_ext_t3_med",
        "taxonomy_list_children_p95",
        "taxonomy_search_subtree_p95",
        "onnx_encode_p95",
    ]
    assert {metric.status for metric in metrics} <= {"PASS", "WARN", "FAIL", "SKIP"}

    lod = next(metric for metric in metrics if metric.key == "lod_t3_pagination_cap")
    assert lod.value is not None and lod.value <= 5000

    # ONNX is unavailable without a model directory, so it must be SKIP (not PASS).
    assert metrics[-1].status == "SKIP"

    # A healthy local run must not produce a hard failure.
    assert all(metric.status != "FAIL" for metric in metrics), [
        (metric.key, metric.value, metric.notes) for metric in metrics
    ]
