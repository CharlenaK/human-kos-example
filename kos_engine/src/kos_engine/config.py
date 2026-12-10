"""Environment and CLI configuration helpers for kos-engine (zero hardcoded user paths)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _default_repo_root() -> Path:
    # kos_engine/src/kos_engine/config.py -> check project root and parent workspace
    here = Path(__file__).resolve()
    project_root = here.parent.parent.parent.parent
    for candidate in (project_root, project_root.parent):
        if (candidate / "kos_build" / "release" / "human_kos_core.sqlite").is_file():
            return candidate
        if (candidate / "data" / "human_kos_core.sqlite").is_file():
            return candidate
    return Path.cwd()


def settings_path_for(root: Path) -> Path:
    """Location of the runtime settings file the `/map` rebind control persists to."""
    return root / ".kos_local" / "engine_settings.json"


def load_engine_settings(path: Path) -> dict:
    """Read persisted engine settings; any unreadable/corrupt file is treated as absent."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_engine_settings(path: Path, *, core_path: Path | str, ext_dir: Optional[Path | str]) -> None:
    """Atomically persist the bound L1 core (and its extension dir) across restarts."""
    payload = {
        "core_path": str(Path(core_path).resolve()),
        "ext_dir": str(Path(ext_dir).resolve()) if ext_dir else None,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class EngineConfig:
    core_path: Path
    ext_dir: Optional[Path]
    model_dir: Optional[Path]
    bridge_db_path: Path
    static_map_dir: Path
    host: str = "127.0.0.1"
    port: int = 8787
    allow_local_only: bool = False
    settings_path: Optional[Path] = None

    @classmethod
    def from_env(
        cls,
        *,
        core_path: Optional[str | Path] = None,
        ext_dir: Optional[str | Path] = None,
        model_dir: Optional[str | Path] = None,
        bridge_db_path: Optional[str | Path] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        allow_local_only: bool = False,
    ) -> "EngineConfig":
        root = _default_repo_root()
        settings_path = settings_path_for(root)
        saved = load_engine_settings(settings_path)
        default_core = (
            root / "kos_build" / "release" / "human_kos_core.sqlite"
            if (root / "kos_build" / "release" / "human_kos_core.sqlite").is_file()
            else root / "data" / "human_kos_core.sqlite"
        )
        # Precedence: explicit CLI flag > environment variable > persisted `/map` rebind >
        # repository default. A saved path that has since disappeared falls back cleanly.
        explicit_core = core_path or os.environ.get("KOS_CORE_DB")
        core_from_settings = False
        if explicit_core:
            resolved_core = Path(explicit_core).resolve()
        elif saved.get("core_path") and Path(str(saved["core_path"])).is_file():
            resolved_core = Path(str(saved["core_path"])).resolve()
            core_from_settings = True
        else:
            resolved_core = default_core

        raw_ext = ext_dir or os.environ.get("KOS_EXT_DIR")
        if raw_ext:
            resolved_ext: Optional[Path] = Path(raw_ext).resolve()
        elif core_from_settings and saved.get("ext_dir") and Path(str(saved["ext_dir"])).is_dir():
            resolved_ext = Path(str(saved["ext_dir"])).resolve()
        else:
            sibling = resolved_core.parent / "human_kos_ext"
            resolved_ext = sibling if sibling.is_dir() else None

        raw_model = model_dir or os.environ.get("KOS_E5_MODEL_DIR")
        if raw_model:
            resolved_model: Optional[Path] = Path(raw_model).resolve()
        else:
            local_model = root / "Data Repository" / "_derived" / "models" / "multilingual-e5-small"
            resolved_model = local_model if (local_model / "model.onnx").is_file() else None

        resolved_bridge = Path(
            bridge_db_path
            or os.environ.get("KOS_BRIDGE_DB")
            or (root / ".kos_local" / "personal_bridge.sqlite")
        ).resolve()

        static_dir = Path(__file__).resolve().parent / "static" / "map"
        return cls(
            core_path=resolved_core,
            ext_dir=resolved_ext,
            model_dir=resolved_model,
            bridge_db_path=resolved_bridge,
            static_map_dir=static_dir,
            host=host or os.environ.get("KOS_HOST", "127.0.0.1"),
            port=int(port or os.environ.get("KOS_PORT", "8787")),
            allow_local_only=allow_local_only,
            settings_path=settings_path,
        )
