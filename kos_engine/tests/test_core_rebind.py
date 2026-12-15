"""Runtime L1 core rebinding (`/map` → POST /v1/engine/rebind-core) and settings persistence."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kos_engine.api.http_app import create_app
from kos_engine.bridge.db import PersonalBridgeDB
from kos_engine.config import load_engine_settings, save_engine_settings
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


def test_engine_settings_roundtrip_and_corrupt_file(tmp_path: Path) -> None:
    settings = tmp_path / "engine_settings.json"
    save_engine_settings(settings, core_path=L1_CORE, ext_dir=L1_EXT_DIR)
    saved = load_engine_settings(settings)
    assert saved["core_path"] == str(L1_CORE.resolve())
    assert saved["ext_dir"] == str(L1_EXT_DIR.resolve())
    assert saved["updated_at"].endswith("Z")

    # A corrupt or missing file is treated as "no persisted setting".
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    assert load_engine_settings(tmp_path / "broken.json") == {}
    assert load_engine_settings(tmp_path / "missing.json") == {}


def test_from_env_prefers_persisted_core_unless_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FEAT-21: a rebind survives a restart, but an explicit --core still wins."""
    from kos_engine import config as config_module

    root = tmp_path
    (root / "kos_build" / "release").mkdir(parents=True)
    default_core = root / "kos_build" / "release" / "human_kos_core.sqlite"
    default_core.write_bytes(b"")
    alt_core = tmp_path / "alt_core.sqlite"
    alt_core.write_bytes(b"")
    save_engine_settings(root / ".kos_local" / "engine_settings.json", core_path=alt_core, ext_dir=None)
    # CI exports KOS_CORE_DB for the downloaded L1; env outranks persisted settings by design,
    # so clear it to exercise the "persisted survives a restart" path.
    monkeypatch.delenv("KOS_CORE_DB", raising=False)
    monkeypatch.delenv("KOS_EXT_DIR", raising=False)
    monkeypatch.setattr(config_module, "_default_repo_root", lambda: root)

    cfg = config_module.EngineConfig.from_env()
    assert cfg.core_path == alt_core.resolve()

    cfg_explicit = config_module.EngineConfig.from_env(core_path=default_core)
    assert cfg_explicit.core_path == default_core.resolve()


def test_rebind_core_endpoint_swaps_workspace_and_persists(tmp_path: Path) -> None:
    ws = KosWorkspace.open_workspace(L1_CORE, L1_EXT_DIR, model_dir=None)
    bridge = PersonalBridgeDB(tmp_path / "personal_bridge.sqlite")
    settings = tmp_path / "engine_settings.json"
    runtime_updates: list[tuple[Path, Path | None, bool]] = []
    app = create_app(
        ws,
        bridge,
        settings_path=settings,
        on_rebind=lambda core, ext, allow: runtime_updates.append((core, ext, allow)),
    )
    client = TestClient(app)
    core_before = ws.get_meta().core_node_count
    try:
        r = client.post(
            "/v1/engine/rebind-core",
            json={"core_path": str(L1_CORE), "ext_dir": str(L1_EXT_DIR), "persist": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert Path(body["core_path"]) == L1_CORE.resolve()
        assert body["persisted"] is True
        assert body["runtime_binding_updated"] is True
        assert body["runtime_binding_error"] is None
        assert runtime_updates == [(L1_CORE.resolve(), L1_EXT_DIR.resolve(), False)]
        assert body["meta"]["core_node_count"] == core_before
        assert json.loads(settings.read_text(encoding="utf-8"))["core_path"] == str(L1_CORE.resolve())

        # The app still serves the (new) workspace afterwards.
        meta = client.get("/v1/meta").json()
        assert meta["meta"]["core_node_count"] == core_before
        assert Path(meta["core_path"]) == L1_CORE.resolve()
        workspace = client.get("/v1/engine/workspace").json()
        assert Path(workspace["core_path"]) == L1_CORE.resolve()
        assert workspace["settings_path"] == str(settings)

        # A missing path is rejected without disturbing the live workspace.
        bad = client.post("/v1/engine/rebind-core", json={"core_path": str(tmp_path / "nope.sqlite")})
        assert bad.status_code == 400
        assert client.get("/health").json()["status"] == "ok"

        # A non-KOS sqlite is rejected by the handshake as well.
        bogus = tmp_path / "bogus.sqlite"
        con = sqlite3.connect(bogus)
        con.execute("CREATE TABLE unrelated (x INTEGER)")
        con.commit()
        con.close()
        bad2 = client.post("/v1/engine/rebind-core", json={"core_path": str(bogus)})
        assert bad2.status_code == 400
        assert "无法打开核心库" in bad2.json()["detail"]
        assert client.get("/health").json()["status"] == "ok"
    finally:
        bridge.close()
        app.state.workspace_slot.get().close()
