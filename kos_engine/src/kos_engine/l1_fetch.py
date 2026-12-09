"""FEAT-10: one-command fetch of the public L1 release with SHA-256 verification.

The public human-kos release publishes MANIFEST.json with a SHA-256 and byte
size for every asset. This module downloads the core database plus the selected
extension packs, verifies each file against the manifest, and writes the
human_kos_ext/ layout the engine auto-detects:

    my-kos-data/
      human_kos_core.sqlite
      human_kos_ext/unesco.sqlite
      ...

Release asset names are basenames (human_kos_ext/x.sqlite is published as
x.sqlite), so the URL is built from the basename while the local path keeps the
manifest layout.

No writes outside the destination directory are performed, and a file is only
replaced after its SHA-256 matches the manifest.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_REPO = "CharlenaK/human-kos"
DEFAULT_TAG = "v1.0.0"
CORE_PATH = "human_kos_core.sqlite"
EXT_PREFIX = "human_kos_ext/"
CHUNK_SIZE = 1024 * 1024
SHA256_HEX_LENGTH = 64

UrlOpen = Callable[..., Any]


class L1FetchError(RuntimeError):
    """Base error for the L1 fetch command."""


class ManifestError(L1FetchError):
    """The release manifest is missing or malformed."""


class ChecksumMismatch(L1FetchError):
    """A downloaded file does not match the manifest SHA-256."""


@dataclass(frozen=True)
class L1Asset:
    path: str
    sha256: str
    size_bytes: int

    @property
    def is_core(self) -> bool:
        return self.path == CORE_PATH

    @property
    def pack_id(self) -> Optional[str]:
        if not self.path.startswith(EXT_PREFIX):
            return None
        return posixpath.basename(self.path)[: -len(".sqlite")]


@dataclass
class AssetOutcome:
    path: str
    status: str  # downloaded | up_to_date | failed
    sha256: str = ""
    error: str = ""


@dataclass
class FetchReport:
    dest: Path
    manifest_url: str
    outcomes: List[AssetOutcome] = field(default_factory=list)

    @property
    def downloaded(self) -> List[str]:
        return [o.path for o in self.outcomes if o.status == "downloaded"]

    @property
    def up_to_date(self) -> List[str]:
        return [o.path for o in self.outcomes if o.status == "up_to_date"]

    @property
    def failed(self) -> List[AssetOutcome]:
        return [o for o in self.outcomes if o.status == "failed"]

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "dest": str(self.dest),
            "manifest_url": self.manifest_url,
            "downloaded": self.downloaded,
            "up_to_date": self.up_to_date,
            "failed": [{"path": o.path, "error": o.error} for o in self.failed],
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_manifest(payload: Any) -> List[L1Asset]:
    """Validate MANIFEST.json and return its assets in manifest order."""
    if not isinstance(payload, dict):
        raise ManifestError("manifest must be a JSON object")
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise ManifestError("manifest has no files[] entries")

    assets: List[L1Asset] = []
    seen = set()
    for raw in files:
        if not isinstance(raw, dict):
            raise ManifestError("manifest files[] entries must be objects")
        path = str(raw.get("path") or "").replace("\\", "/").strip()
        sha256 = str(raw.get("sha256") or "").lower().strip()
        if not path:
            raise ManifestError("manifest entry without path")
        if len(sha256) != SHA256_HEX_LENGTH or any(c not in "0123456789abcdef" for c in sha256):
            raise ManifestError(f"manifest entry has an invalid sha256: {path}")
        try:
            size_bytes = int(raw.get("size_bytes") or 0)
        except (TypeError, ValueError) as exc:
            raise ManifestError(f"manifest entry has an invalid size_bytes: {path}") from exc
        if path in seen:
            raise ManifestError(f"duplicate manifest path: {path}")
        seen.add(path)
        assets.append(L1Asset(path=path, sha256=sha256, size_bytes=size_bytes))
    return assets


def select_assets(assets: Sequence[L1Asset], packs: str = "all") -> List[L1Asset]:
    """Return the core asset plus the requested extension packs."""
    packs = (packs or "all").strip()
    core = [a for a in assets if a.is_core]
    if not core:
        raise ManifestError(f"manifest does not list {CORE_PATH}")
    extensions = [a for a in assets if a.path.startswith(EXT_PREFIX)]

    if packs == "core":
        selected_ext: List[L1Asset] = []
    elif packs == "all":
        selected_ext = extensions
    else:
        wanted = {item.strip() for item in packs.split(",") if item.strip()}
        available = {a.pack_id for a in extensions}
        missing = sorted(wanted - available)
        if missing:
            raise ManifestError(
                "unknown extension pack(s): " + ", ".join(missing)
                + "; available: " + ", ".join(sorted(x for x in available if x))
            )
        selected_ext = [a for a in extensions if a.pack_id in wanted]

    return core + sorted(selected_ext, key=lambda a: a.path)


def _manifest_url(repo: str, tag: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/MANIFEST.json"


def _asset_url(repo: str, tag: str, asset: L1Asset) -> str:
    # Release asset names are basenames: human_kos_ext/x.sqlite ships as x.sqlite.
    return f"https://github.com/{repo}/releases/download/{tag}/{posixpath.basename(asset.path)}"


def _read_url(urlopen: UrlOpen, url: str, timeout: float) -> bytes:
    with urlopen(url, timeout=timeout) as response:
        return response.read()


def _download_to(urlopen: UrlOpen, url: str, part: Path, timeout: float) -> None:
    part.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(url, timeout=timeout) as response, part.open("wb") as handle:
        shutil.copyfileobj(response, handle, CHUNK_SIZE)


def fetch_l1(
    dest: Path | str,
    *,
    repo: str = DEFAULT_REPO,
    tag: str = DEFAULT_TAG,
    packs: str = "all",
    verify_only: bool = False,
    force: bool = False,
    urlopen: Optional[UrlOpen] = None,
    timeout: float = 300.0,
    log: Optional[Callable[[str], None]] = None,
) -> FetchReport:
    """Download and verify the L1 core database plus extension packs into dest."""
    destination = Path(dest).expanduser()
    manifest_url = _manifest_url(repo, tag)
    opener = urlopen or urllib.request.urlopen
    emit = log or (lambda message: None)

    try:
        payload = json.loads(_read_url(opener, manifest_url, timeout).decode("utf-8"))
    except L1FetchError:
        raise
    except Exception as exc:
        raise L1FetchError(f"cannot read manifest {manifest_url}: {exc}") from exc

    assets = select_assets(parse_manifest(payload), packs)
    report = FetchReport(dest=destination, manifest_url=manifest_url)

    for asset in assets:
        target = destination / asset.path
        if target.is_file() and not force:
            if target.stat().st_size == asset.size_bytes and sha256_file(target) == asset.sha256:
                report.outcomes.append(AssetOutcome(asset.path, "up_to_date", asset.sha256))
                emit(f"[OK  ] {asset.path} (up to date)")
                continue
            if verify_only:
                report.outcomes.append(
                    AssetOutcome(asset.path, "failed", asset.sha256, "checksum mismatch")
                )
                emit(f"[FAIL] {asset.path}: checksum mismatch")
                continue

        if verify_only:
            report.outcomes.append(
                AssetOutcome(asset.path, "failed", asset.sha256, "missing (run without --verify-only)")
            )
            emit(f"[FAIL] {asset.path}: missing")
            continue

        part = target.with_name(target.name + ".part")
        try:
            _download_to(opener, _asset_url(repo, tag, asset), part, timeout)
            actual_size = part.stat().st_size
            actual_sha = sha256_file(part)
            if actual_sha != asset.sha256:
                raise ChecksumMismatch(
                    f"SHA-256 mismatch for {asset.path}: {actual_sha} != {asset.sha256}"
                )
            if asset.size_bytes and actual_size != asset.size_bytes:
                raise ChecksumMismatch(
                    f"size mismatch for {asset.path}: {actual_size} != {asset.size_bytes}"
                )
            os.replace(part, target)
            report.outcomes.append(AssetOutcome(asset.path, "downloaded", asset.sha256))
            emit(f"[GET ] {asset.path} ({actual_size} bytes, sha256 verified)")
        except Exception as exc:
            part.unlink(missing_ok=True)
            report.outcomes.append(AssetOutcome(asset.path, "failed", asset.sha256, str(exc)))
            emit(f"[FAIL] {asset.path}: {exc}")

    return report
