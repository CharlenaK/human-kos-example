# Release Checklist (`human-kos-example`)

This checklist defines the required gates before and after cutting a GitHub Release for **Human KOS Example** (L2 engine + 2D World Map + Open WebUI thin adapter kit).

## 1. Semantic Versioning Rules

- **Patch (`vX.Y.Z+1`)**: Bug fixes, adapter compatibility updates, and documentation updates.
- **Minor (`vX.Y+1.0`)**: New engine/map/adapter capabilities without breaking the Adapter Contract or DB III schema.
- **Major (`vX+1.0.0`)**: Breaking changes to the Adapter Contract or DB III schema.

## 2. Pre-Release Gates

- [ ] **`CHANGELOG.md` complete**: Move items from `[Unreleased]` under the new version heading with release date (`YYYY-MM-DD`) and verify every closed `BUG` / `FEAT` / `IMPR` item for this repository is listed.
- [ ] **Design system & map bundle**:
  ```bash
  python docs/design-rules/tokens_guard.py --check
  ```
  - [ ] `tokens_guard.py --check` reports `0 violations`.
  - [ ] If `kos_engine/web/src/` changed, rebuild with `pnpm build` and verify `kos_engine/src/kos_engine/static/map/index.html` is `<= 5 MB` with zero external CDN links.
- [ ] **Full Python & contract test suite**:
  ```bash
  cd kos_engine
  uv run pytest tests/ ../adapters/open_webui/tests/ -q
  ```
  - [ ] All tests pass (zero failures).
- [ ] **Engine health probe**:
  ```bash
  cd kos_engine
  uv run kos-engine probe
  ```
  - [ ] Confirms `core_nodes = 84552` and `encoder_available = true`.
- [ ] **Performance baseline report (IMPR-10)**:
  ```bash
  cd kos_engine
  uv run python scripts/perf_report.py --profile local
  ```
  - [ ] `FAIL` count is `0`; review any `WARN` row before tagging.
  - [ ] `ONNX` is advisory only: it is `SKIP`ped when the `multilingual-e5-small` folder is absent and never blocks a release.
- [ ] **Hygiene & boundary scan**:
  - [ ] `loopx check --scan-path "human_kos_example/"` (or manual audit) reports `0 errors` and `0 warnings`: no personal data, `.sqlite` binaries, credentials, or local machine paths in tracked files.
  - [ ] L1 release assets (`kos_build/release/`) are untouched and `Client Reference/` has zero modifications.
- [ ] **Open WebUI compatibility & rollback notice**:
  - [ ] Confirm tested Open WebUI version matches `README.md` / `docs/OPEN_WEBUI_GUIDE.md` / Function frontmatter.
  - [ ] If upstream Open WebUI introduced irreversible DB migrations, verify `docs/OPEN_WEBUI_GUIDE.md` §10 and `CHANGELOG.md` document the backup/rollback path.

## 3. Tagging & Publishing

- [ ] Create an annotated tag on `main`:
  ```bash
  git tag -a vX.Y.Z -m "Human KOS Example vX.Y.Z — <summary>"
  git push origin vX.Y.Z
  ```
- [ ] Create the GitHub Release from the tag and paste the corresponding `CHANGELOG.md` section into the Release notes.

## 4. Post-Release Verification

- [ ] If Release assets are attached, verify every asset's `size_bytes` and SHA-256 checksum.
- [ ] Backfill the tagged commit hash (7-char short SHA) into `CHANGELOG.md` and the maintenance backlog baseline table.
