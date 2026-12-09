"""FEAT-09 regression guards: map keyboard navigation and screen-reader hooks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

KOS_ENGINE_DIR = Path(__file__).resolve().parents[1]
BUNDLE = KOS_ENGINE_DIR / "src" / "kos_engine" / "static" / "map" / "index.html"
MAIN_TS = KOS_ENGINE_DIR / "web" / "src" / "main.ts"
MAP_TS = KOS_ENGINE_DIR / "web" / "src" / "mapView.ts"


@pytest.mark.skipif(not BUNDLE.is_file(), reason="built map bundle not found")
def test_built_bundle_exposes_map_landmark_and_skip_link() -> None:
    html = BUNDLE.read_text(encoding="utf-8")

    assert 'class="kos-skip-link"' in html
    assert 'href="#sigma-container"' in html
    assert 'role="application"' in html
    assert 'aria-describedby="map-keyboard-help"' in html
    assert 'id="map-keyboard-help"' in html
    assert 'id="map-live-status"' in html
    assert "aria-keyshortcuts=" in html
    assert 'aria-pressed="true"' in html  # LoD T1 ships pressed
    assert 'aria-controls="view-map"' in html
    assert 'aria-controls="view-workbench"' in html
    assert 'role="dialog"' in html  # search popover and node drawer
    assert "kos-sr-only" in html


@pytest.mark.skipif(not BUNDLE.is_file(), reason="built map bundle not found")
def test_bundle_stays_single_file_small_and_cdn_free() -> None:
    raw = BUNDLE.read_bytes()
    assert len(raw) < 5 * 1024 * 1024
    html = raw.decode("utf-8")
    assert not re.search(
        r'<(?:script|link)\b[^>]*(?:src|href)=["\']https?://', html, re.IGNORECASE
    )


def test_web_sources_implement_keyboard_navigation() -> None:
    main = MAIN_TS.read_text(encoding="utf-8")
    assert "panBy" in main and "zoomBy" in main
    assert '"ArrowLeft"' in main and '"ArrowRight"' in main
    assert '"ArrowUp"' in main and '"ArrowDown"' in main
    assert "map-live-status" in main
    assert 'setAttribute("aria-pressed"' in main
    assert "lastFocusedBeforeDrawer" in main
    assert "closeSearchPopover" in main

    map_source = MAP_TS.read_text(encoding="utf-8")
    assert "panBy(dx: number, dy: number)" in map_source
    assert "zoomBy(factor: number)" in map_source
