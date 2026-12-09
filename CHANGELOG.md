# Changelog

All notable changes to **Human KOS Example** (`human-kos-example`, L2 engine + 2D World Map + Open WebUI zero-fork adapter kit) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html):
- **Patch (`0.0.x`)**: fixes and documentation updates.
- **Minor (`0.x.0`)**: new capabilities without breaking the Adapter Contract or DB III schema.
- **Major (`x.0.0`)**: breaking changes to the Adapter Contract or DB III schema.

Release procedures and verification gates are defined in [`docs/RELEASE_CHECKLIST.md`](./docs/RELEASE_CHECKLIST.md).

## [Unreleased]

### Added
- **`FEAT-09`**: Added keyboard navigation to the 2D map (arrow keys pan, `+` / `-` zoom, `0` / `Home` reset, status announced via an `aria-live` region), WAI-ARIA tab roving focus, `aria-pressed` facet/LoD state, dialog semantics for the search popover and node drawer with focus restoration, and keyboard-activatable result/neighbour rows; the single-file bundle stays below 5 MB with zero CDN references.
- **`FEAT-10`**: Added `kos-engine fetch-l1`, which downloads the public L1 core database and extension packs, verifies every file against `MANIFEST.json` SHA-256 and size, writes the `human_kos_ext/` layout the engine auto-detects, and supports `--packs`, `--verify-only`, and `--force`; covered by `tests/test_fetch_l1.py` and documented in both READMEs.
- **`IMPR-10`**: Added [`kos_engine/scripts/perf_report.py`](./kos_engine/scripts/perf_report.py), a performance baseline report covering Chinese FTS5 P95, the LoD T3 pagination cap, full-map T1/T3 viewport latency for the core atlas and mounted extension packs, and `FEAT-17` taxonomy navigation, with separate `local` / `ci` thresholds (soft `::warning::`, hard `::error::`) and optional JSON / `$GITHUB_STEP_SUMMARY` output; ONNX encoding is measured but soft-only. Wired into `.github/workflows/ci.yml`, covered by `tests/test_perf_report.py`, and documented in `docs/RELEASE_CHECKLIST.md`.
- **`IMPR-08`**: Added a Roadmap section to `README.md` / `README_zh.md` covering `v0.1.0`, the unreleased `v0.1.1` work, and planned `FEAT` / `IMPR` items, so the landing pages no longer stop at the initial implementation.
- **`IMPR-01` / `IMPR-05`**: Added GitHub Actions CI workflow (`.github/workflows/ci.yml`) and `.gitattributes` running `tokens_guard.py --check`, frontend `pnpm build`, `< 5 MB` zero-CDN map bundle assertions, `static/map/index.html` build-sync verification, public L1 release caching, full `pytest` suite, and `kos-engine probe`.
- **`IMPR-06`**: Documented the key dependency minimum & locked version table in [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) §5 and expanded `tests/test_dependency_declarations.py` to verify all runtime and dev dependency floors against `uv.lock`.
- **`FEAT-19`**: Session-unrelated Open WebUI adapter — zero-bubble `Human KOS Auto-Attach Action` (`adapters/open_webui/functions/kos_auto_attach_action.py`) with compact `StatusHistory` UI, plus Filter `/attach` autonomous sidecar mode, `/attach-manual` fallback, B1 collapsible `<details>` output, and automatic KOS command history stripping from normal LLM turns (`4575aaa`, PR #8).
- **`FEAT-18`**: L2 autonomous `/attach` orchestrator (`kos_engine/bridge/auto_attach.py`) with host-callback `prepare`/`step` routes and direct sidecar `POST /v1/bridge/attach/auto`, L1 existence/facet/non-root validation, and idempotent DB III commits (`binding_source=auto_attach`) (`2d7552d`, PR #8).
- **`FEAT-17`**: L2 hierarchical taxonomy navigation primitives (`atlas`, `list_children`, `search_subtree`) with zero L1 changes, exposed via HTTP and 3 new read-only MCP tools (13 read-only MCP tools total) (`2d7552d`, PR #8).
- **`IMPR-14`**: Unlisted/incognito session TTL aging (`PersonalBridgeDB.expire_unlisted_sessions()`, `POST /v1/bridge/sessions/expire-unlisted`, and Filter Valve `unlisted_session_ttl_days=30`) triggered during `/attach gc scan` (`7f150c8`, `0cefa07`, PR #7).
- **`FEAT-16`**: Map viewport and Voronoi partitions now union mounted standard extension packs with `pack_id` provenance handles (`738789e`, `8876fc1`, PR #3).
- **`FEAT-13` / `FEAT-14` / `FEAT-15`**: Reversible DB III session deletion, Open WebUI `chat.deleted` / `chat.deleted_all` Event Function sync (`kos_chat_delete_sync.py`), dangling reconciliation, and `/attach gc scan` diff command (`f875a4d`, PR #2).
- **`IMPR-11`**: Human-readable extension pack names (`【中文全称（英文缩写）】`) in the `/map` mount bar and standing `CC BY-SA` notice (`449d4a9`, PR #4).
- **`IMPR-02`**: Added repository [`CHANGELOG.md`](./CHANGELOG.md) and [`docs/RELEASE_CHECKLIST.md`](./docs/RELEASE_CHECKLIST.md) aligned with the semantic versioning and release gates.

### Changed
- **Open WebUI `v0.14.0` compatibility pass**: Updated adapter metadata, docs, contract tests, and `adapters/open_webui/automations/serendipity_rrule.json` `schema_note` for Open WebUI `v0.14.0` (`{triggers, action}` automation schema, `code` automation option, and "Save Chat" temporary-chat boundary).
- **`IMPR-12`**: Documented Open WebUI upgrade & rollback paths in [`docs/OPEN_WEBUI_GUIDE.md`](./docs/OPEN_WEBUI_GUIDE.md) §10 (volume backup restore vs. `alembic downgrade 9f6c2a8d1b43`, including the irreversible `3b7e1c9a5f20_hash_api_keys` caveat in `v0.14.0`).
- **`IMPR-13`**: Aligned Open WebUI version references to `v0.13.5` and corrected `serendipity_rrule.json` `schema_note` (`6b93e94`, PR #6).
- **Performance**: Skipped redundant `ORDER BY` on constant-`info_content` LoD tiers, reducing full-atlas T3 query time from 887 ms to 573 ms (`c1e54d6`, PR #5).

### Fixed
- **`BUG-10`**: `/attach gc scan` no longer misclassifies incognito/temporary chats (`temporary:` / `local:`) as deleted source conversations (`d1d087e`, PR #6).
- **`BUG-01`**: Added MCP Apps guest-side handshake (`ui/initialize` → `ui/notifications/initialized` and `ui/resource-teardown`) in `web/src/mcpHost.ts` so Open WebUI no longer shows `App did not initialize` after 30 s (`0cef243`, PR #5).
- **`BUG-03`**: Tightened `pyproject.toml` dependency floor from `mcp>=1.8.0` to `mcp>=2.3.0` to match `uv.lock` and added a lockfile-consistency test (`80f3514`, PR #5).
- **`BUG-09`**: Removed model-callable write tool `kos_attach_session` from the MCP surface and stripped `tool_ids`/`tools`/`tool_servers` during `/attach confirm` turns (`b551a58`, PR #5).
- **`BUG-06` / `BUG-07` / `BUG-08`**: Folded high-degree hub fans (32-edge budget), allocated per-tier LoD quotas so T3 and tier-3 extension packs remain visible, and made 2-hop edge expansion single and cancellable (`590153f`, `728894b`, `0572ccc`, PR #4).
- **`BUG-04` / `BUG-05`**: Replaced shared toast element with a standing `CC BY-SA` notice driven by `/v1/meta` and deduplicated shared `comp:*` bridge nodes when mounting `compendium` (`738789e`, `8876fc1`, PR #3).
- **`D-01`–`D-15`**: Fixed real-container deployment issues — MCP default port 8788, `--allow-host` for Docker DNS rebinding, `public_map_base` Valve separation, `_meta.ui.csp` for MCP Apps, Action `status` event & newline, RRULE `server:mcp:human-kos-engine` ID, and dynamic HUD extension-pack mounting (`513197c`, PR #1).

## [0.1.0] - 2026-11-23

Tag `v0.1.0` → `45d4998`.

### Added
- Initial Phase 3 reference implementation: `kos-engine` (FastAPI + FastMCP + SQLite FTS5/ONNX hybrid retrieval + DB III `personal_bridge.sqlite`), self-contained 2D Knowledge World Map (`static/map/index.html`), DTCG design system + `tokens_guard.py`, Open WebUI zero-fork thin adapter kit, and Cherry Studio / Open WebUI dry-run importers.
