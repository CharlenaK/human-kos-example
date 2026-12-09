"""FEAT-10: tests for the one-command L1 fetch (fetch-l1)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from kos_engine.l1_fetch import (
    ManifestError,
    fetch_l1,
    parse_manifest,
    select_assets,
    sha256_file,
)


class _FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _FakeRelease:
    """Serve MANIFEST.json and release assets from an in-memory mapping."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float | None = None) -> _FakeResponse:
        self.urls.append(url)
        for name, data in self.files.items():
            # Release assets are addressed by basename, while the manifest keeps
            # the human_kos_ext/ layout path.
            if url.endswith(name.rsplit("/", 1)[-1]):
                return _FakeResponse(data)
        raise OSError(f"404: {url}")


def _manifest(files: dict[str, bytes]) -> bytes:
    return json.dumps(
        {
            "files": [
                {
                    "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                }
                for path, data in files.items()
            ]
        }
    ).encode("utf-8")


def _release(files: dict[str, bytes]) -> _FakeRelease:
    return _FakeRelease({**files, "MANIFEST.json": _manifest(files)})


CORE = b"core-db-bytes"
UNESCO = b"unesco-pack"
LCSH = b"lcsh-pack"


def test_fetch_downloads_core_and_packs_into_the_expected_layout(tmp_path: Path) -> None:
    files = {
        "human_kos_core.sqlite": CORE,
        "human_kos_ext/unesco.sqlite": UNESCO,
        "human_kos_ext/lcsh.sqlite": LCSH,
    }
    web = _release(files)
    report = fetch_l1(tmp_path, urlopen=web)

    assert report.ok, report.to_dict()
    assert sorted(report.downloaded) == sorted(files)
    assert (tmp_path / "human_kos_core.sqlite").read_bytes() == CORE
    assert (tmp_path / "human_kos_ext" / "unesco.sqlite").read_bytes() == UNESCO
    assert not list(tmp_path.rglob("*.part"))
    # Release assets are basenames; the human_kos_ext/ prefix is layout only.
    assert any(url.endswith("/unesco.sqlite") for url in web.urls)
    assert not any("human_kos_ext/unesco.sqlite" in url for url in web.urls)


def test_second_run_is_idempotent_and_skips_asset_downloads(tmp_path: Path) -> None:
    files = {"human_kos_core.sqlite": CORE, "human_kos_ext/unesco.sqlite": UNESCO}
    web = _release(files)
    assert fetch_l1(tmp_path, urlopen=web).ok

    web.urls.clear()
    report = fetch_l1(tmp_path, urlopen=web)
    assert report.ok
    assert sorted(report.up_to_date) == sorted(files)
    assert report.downloaded == []
    # Only the manifest is fetched; no asset is re-downloaded.
    assert len(web.urls) == 1


def test_verify_only_never_downloads(tmp_path: Path) -> None:
    files = {"human_kos_core.sqlite": CORE, "human_kos_ext/unesco.sqlite": UNESCO}
    web = _release(files)
    report = fetch_l1(tmp_path, urlopen=web, verify_only=True)

    assert not report.ok
    assert len(report.failed) == 2
    assert not (tmp_path / "human_kos_core.sqlite").exists()
    assert len(web.urls) == 1  # manifest only


def test_checksum_mismatch_keeps_the_target_absent(tmp_path: Path) -> None:
    files = {"human_kos_core.sqlite": CORE}
    payload = json.loads(_manifest(files))
    payload["files"][0]["sha256"] = "0" * 64
    web = _FakeRelease({**files, "MANIFEST.json": json.dumps(payload).encode("utf-8")})

    report = fetch_l1(tmp_path, urlopen=web)

    assert not report.ok
    assert not (tmp_path / "human_kos_core.sqlite").exists()
    assert not list(tmp_path.rglob("*.part"))
    assert "SHA-256 mismatch" in report.failed[0].error


def test_select_assets_supports_all_core_and_named_packs() -> None:
    assets = parse_manifest(json.loads(_manifest({
        "human_kos_core.sqlite": CORE,
        "human_kos_ext/unesco.sqlite": UNESCO,
        "human_kos_ext/lcsh.sqlite": LCSH,
    })))

    assert [a.path for a in select_assets(assets, "all")] == [
        "human_kos_core.sqlite",
        "human_kos_ext/lcsh.sqlite",
        "human_kos_ext/unesco.sqlite",
    ]
    assert [a.path for a in select_assets(assets, "core")] == ["human_kos_core.sqlite"]
    assert [a.path for a in select_assets(assets, "unesco")] == [
        "human_kos_core.sqlite",
        "human_kos_ext/unesco.sqlite",
    ]
    with pytest.raises(ManifestError):
        select_assets(assets, "not_a_pack")


def test_parse_manifest_rejects_invalid_sha256() -> None:
    with pytest.raises(ManifestError):
        parse_manifest({"files": [{"path": "human_kos_core.sqlite", "sha256": "abc"}]})
    with pytest.raises(ManifestError):
        parse_manifest({"files": []})


def test_sha256_file_matches_hashlib(tmp_path: Path) -> None:
    target = tmp_path / "blob.bin"
    target.write_bytes(CORE)
    assert sha256_file(target) == hashlib.sha256(CORE).hexdigest()
