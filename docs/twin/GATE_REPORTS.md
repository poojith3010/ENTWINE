# ENTWINE Digital Twin — Gate Reports

---

## Gate 0 — Clean Baseline and Bug Fixes

- **Date:** 2026-12-02
- **Status:** **PASS**
- **What was done:**
  1. Archived leftover dashboard work (`18` code files, excluding `real time energy data.zip` and `real time energy data/`) onto branch `archive/dashboard-leftovers` (`10a364d`), and restored `feature/digital-twin-implementation` cleanly to `db93a67`.
  2. Brought up TimescaleDB (`entwine_timescaledb`), applied `002_simulated_live_meter.sql`, restored Module 1 registry rows (`PH-01` building name and `sub_panel` meter types, removing unreferenced leftover meter rows `PH-01-DG1`/`PH-01-VCB`), and documented baseline row counts and test observations in `docs/twin/BASELINE.md`.
  3. Fixed the IST → UTC bug in `ingestion/ingest_a_block.py` using `ingestion.normalize.parse_xls_timestamp` (`Asia/Kolkata` → `UTC`) and reloaded `state_telemetry` for `PH-A-MAIN` (`502,920` rows; `33,528` timestamps `2024-12-31 18:45:00+00` → `2025-12-31 18:30:00+00`).
  4. Updated `/api/v1/telemetry/{meter_code}/window`, `/monthly`, and `/anomaly-window` in `api/main.py` to anchor default queries to `MAX(time)` with optional explicit `start`/`end` UTC query parameters; fixed `TestClient` pool isolation (`NullPool` under `PYTEST_CURRENT_TEST`, module-scoped fixture) and stale `fetch_latest_anomaly` reference in `tests/test_block_a_e2e.py`.
  5. Added `tests/test_phase0_fixes.py` covering IST→UTC parsing, DB timestamp parity between `state_telemetry` and `interval_telemetry`, and historical `/window` + `/monthly` + `/anomaly-window` responses.
- **Gate 0 checks:**
  - `python registry/validate_registry.py`: **MODULE 1: PASS**
  - `python -m ingestion.run --validate`: **15/15 passed**
  - `python -m pytest -q`: **64 passed** in `37.69s` (0 failed, 0 errors)
- **Measured numbers:**
  - `interval_telemetry` total curated rows across the 9 in-scope sources: **281,987** (`A_BLOCK` = `33,620` = `33,528` XLS + `92` CSV).
  - `state_telemetry` (`PH-A-MAIN`): `502,920` rows before and after reload; timestamps `100%` identical to `POWERHOUSE_1.A_BLOCK` XLS rows in `interval_telemetry`.

---

## Gate 1 — Unified Data Model and Asset Graph

- **Date:** 2026-12-02
- **Status:** **PASS**
- **What was done:**
  1. Implemented canonical resolver `registry/resolve.py::resolve_asset_code` (`PH-A-MAIN` → `PH-01-A`, `PH-A-BLK` → `PH-01`), retired `PH-A-MAIN` (`is_active = FALSE`) without deleting rows, and wired the resolver into `models/`, `api/`, and `dashboard/`.
  2. Applied `migrations/003_twin_state_layer.sql`: `v_state_telemetry_compat`, `twin_asset_edges` (`7` unconfirmed edges among in-scope sources, `0` quarantined edges), continuous aggregates `cagg_telemetry_1h` (`70,598` rows) and `cagg_telemetry_1d` (`3,033` rows) using `last()` for cumulative energy counters, and `baseline_parameters` extensions (`measurement_source_id`, `content_hash`).
  3. Switched `models/twin_data_connector.py` to read wide UTC-indexed DataFrames from `interval_telemetry` for all 9 in-scope sources.
  4. Implemented `twin/baseline.py` (`4,056` rows across 8 sources × `507` params; `DG_1` excluded) and `twin/reconcile.py` (`docs/twin/RECONCILIATION_PHASE1.md`).
- **Gate 1 checks:**
  - `python -m pytest -q`: **71 passed** in `45.80s` (including `test_asset_resolver.py` and `test_phase1_unified.py`).
  - `python registry/validate_registry.py`: **MODULE 1: PASS**.
  - `python -m ingestion.run --validate`: **15/15 passed**.
  - `python -m twin.reconcile`: reported `2,130` daily report comparisons and `31,284` `MAIN_VCB` vs block-sum intervals (mean `MAIN_VCB` `466.180 kW` vs mean 6-block sum `54.661 kW`; unexplained residual `411.519 kW`, never forced to zero).

---

## Gate 2 — Shadow State and Sync Loop

- **Date:** 2026-12-02
- **Status:** **PASS**
- **What was done:**
  1. Applied `migrations/004_twin_shadow_state.sql` (`twin_state`, `twin_state_history` hypertable, `twin_sync_runs`, `twin_checks`, `twin_energy_balance`).
  2. Implemented `SourceAdapter` protocol (`twin/adapters/base.py`), `ReplayAdapter` (`twin/adapters/replay.py`), empirical quality/physics checks (`twin/sync/checks.py`, documented in `docs/twin/CHECKS.md`), system energy balance (`twin/balance.py`), batched sync loop (`twin/sync/loop.py`, `twin/sync/state.py`), parity verifier (`twin/parity.py`), and worker CLI (`twin/worker.py`).
  3. Implemented Phase 2 FastAPI v2 endpoints (`/state`, `/state/{asset_code}`, `/history/{asset_code}`, `/checks`, `/energy-balance`, `/sync/start`, `/sync/stop`, `/sync/status`, `/stream` SSE) in `api/twin_v2.py` + `api/db.py`.
- **Gate 2 checks:**
  - Full replay #1 (`speed=0`): `ticks=33,835`, `rows=281,987`, `checks_flagged=22,792`, `balance_rows=65,796` in `66.04s`.
  - Full replay #2 (`speed=0`): `ticks=33,835`, `rows=281,987` in `66.73s`; R6 content hashes **identical across all 9 sources**.
  - `python -m twin.parity`: **PASS for R1–R7 on all 9 sources** (`1,000/1,000` raw spot checks per source; `R5 scope parity = True`, `9` `twin_state` rows, `0` out-of-scope rows). Report in `docs/twin/REPLICATION_REPORT.md`.
  - `DG_1.source_status = 'source_ended'` after replaying past `2025-12-24 09:45 UTC` without fail flags.
  - `python -m pytest -q`: **84 passed** in `86.42s` (all pre-existing + Phase 0 + Phase 1 + Phase 2 tests).


