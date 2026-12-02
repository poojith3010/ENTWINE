# ENTWINE Digital Twin — Architecture & Implementation Decisions

## D0.1 — Archiving abandoned dashboard leftovers
- **What:** Committed modified and untracked leftover files from the abandoned dashboard effort to branch `archive/dashboard-leftovers` (`10a364d`), excluding `real time energy data.zip` and `real time energy data/`, and restored `feature/digital-twin-implementation` to `db93a67`.
- **Why:** Preserves prior experimental work without polluting the baseline or committing large data archives. No code was imported from the archive branch.

## D0.2 — Restoring Module 1 / Module 2 registry consistency in the live DB
- **What:** Restored `buildings` (`PH-01` `building_name = 'Main Powerhouse Block'`, `floor_area_sqm = 2400.0`, `floor_count = 2`), restored `meters.meter_type = 'sub_panel'` for `PH-01-B`, `PH-01-B-UPS`, `PH-01-C`, `PH-01-D`, `PH-01-E`, `PH-01-LTG`, and deleted the 2 unreferenced leftover meter rows `PH-01-DG1` and `PH-01-VCB` (which belong to `equipment`, not `meters`, and had 0 referencing rows). Left the 6 empty leftover tables (`baseline_cache`, `calendar_events`, `calendar_event_assets`, `investigation_records`, `investigation_notes`, `sim_run_metadata`) untouched.
- **Why:** Prior execution of the archived `seed_powerhouse1.py` had mutated those registry rows, breaking `registry/validate_registry.py` and `tests/test_integration.py::test_register_assets_idempotent`.

## D0.3 — Fixing baseline test isolation and stale dashboard test
- **What:**
  1. In `api/main.py`, configured `ENGINE` to use `sqlalchemy.pool.NullPool` when `PYTEST_CURRENT_TEST` is set, and changed `api_client` fixture in `tests/test_block_a_e2e.py` from `scope="session"` to `scope="module"`.
  2. Updated `tests/test_block_a_e2e.py::TestDashboard::test_fetch_latest_anomaly_returns_live_data` to use `dashboard.app.fetch_state` instead of the removed `fetch_latest_anomaly`.
- **Why:** `test_block_a_e2e.py` held a `TestClient` open for the entire pytest session, causing `test_sim_api.py`'s `TestClient` to hit asyncpg cross-event-loop `RuntimeError`s. Additionally, `dashboard/app.py` had already refactored `fetch_latest_anomaly` into `fetch_state` in commit `9cd5d32`/`2d79ff1` prior to `db93a67`.

## D0.4 — Fixing IST→UTC timestamp bug in `ingestion/ingest_a_block.py`
- **What:** Replaced `pd.to_datetime(df["time"], errors="coerce", utc=True)` (which misinterpreted IST wall-clock strings as UTC, shifting Block A `state_telemetry` forward by +05:30) with `_parse_ist_timestamp_to_utc`, delegating XLS strings to `ingestion.normalize.parse_xls_timestamp` (`Asia/Kolkata` → `UTC`) and localizing any naive datetimes to `Asia/Kolkata` before converting to `UTC`.
- **Row counts before/after reload (`PH-A-MAIN`, `meter_id=14`):**
  - Before reload: `502,920` rows (`33,528` timestamps, `2025-01-01 00:15:00+00` → `2026-01-01 00:00:00+00`).
  - After reload: `502,920` rows (`33,528` timestamps, `2024-12-31 18:45:00+00` → `2025-12-31 18:30:00+00`), matching `interval_telemetry` for `POWERHOUSE_1.A_BLOCK` (`New Tabular Report for report(2).xls`) timestamp-for-timestamp.
- **Note on `anomaly_events`:** The 2 existing `anomaly_events` rows at `2025-01-02 08:45:00+00` remain within the corrected `state_telemetry` range (`2024-12-31 18:45`..`2025-12-31 18:30`), so `/anomaly-window` continues to return data.

## D0.5 — Anchoring v1 window/monthly endpoints to `MAX(time)`
- **What:** Updated `/api/v1/telemetry/{meter_code}/window`, `/monthly`, and `/anomaly-window` in `api/main.py` to anchor default lookbacks to the asset's `MAX(state_telemetry.time)` instead of `NOW()`, and added optional `start`/`end` UTC query parameters while preserving existing response models.
- **Why:** Dataset telemetry ends in Dec 2025 / Jan 2026; anchoring to `NOW()` caused `/window?hours=48` and `/monthly` to return 404 on historical data.

## D1.1 — Retiring `PH-A-MAIN` / `PH-A-BLK` without deleting rows
- **What:** Added `registry/resolve.py::resolve_asset_code` (`PH-A-MAIN` → `PH-01-A`, `PH-A-BLK` → `PH-01`), added nullable `notes` to `meters`, set `meters.is_active = FALSE` (`notes = 'superseded by PH-01-A'`) on `PH-A-MAIN`, and set `buildings.notes = 'superseded by PH-01 / PH-01-A'` on `PH-A-BLK`. Updated `tests/test_block_a_e2e.py::TestAssetRegistry::test_pha_main_meter_exists` to assert `is_active is False`.
- **Why:** `state_telemetry` and `anomaly_events` still FK-reference `PH-A-MAIN` (`meter_id = 14`), so rows must be preserved while marking them superseded.

## D1.2 — Unified wide reader (`models/twin_data_connector.py`) and `v_state_telemetry_compat`
- **What:** Switched `get_building_state_df` to read wide UTC-indexed frames directly from `interval_telemetry` via `measurement_sources` and `resolve_asset_code` (through `get_asset_telemetry_df`), returning all 17 canonical metrics as `float`. Created `v_state_telemetry_compat` (long EAV view for `PH-01-A`) and marked `state_telemetry` deprecated in code comments.
- **Why:** Enables all 9 in-scope sources to be read uniformly without breaking existing callers (`orchestrator`, `sim_pipeline`, `test_twin_data_connector`).

## D1.3 — `twin_asset_edges` seeding from `registry/asset_mapping.csv`
- **What:** Seeded `7` edges in `twin_asset_edges`: `B_BLOCK -> B_BLOCK_UPS` (`parent_asset = PH-01-B`, `strong_inference`) and `MAIN_VCB -> {A_BLOCK, B_BLOCK, C_BLOCK, D_BLOCK, E_BLOCK, LIGHTING}` (`strong_inference`). All `7` have `confirmed = FALSE`. `DG_1` has no stated parent/child edge in `asset_mapping.csv`, so no edge was fabricated for it. No edges touch `POWERHOUSE_1_INCOMER`, `FROM_POWERHOUSE_2`, or `TO_POWERHOUSE_2`.
- **Why:** Preserves topology honesty (`confirmed = TRUE` only when explicitly confirmed in `asset_mapping.csv`).

## D1.4 — Continuous aggregates and baseline derivation (`twin/baseline.py`)
- **What:** Created `cagg_telemetry_1h` (70,598 rows) and `cagg_telemetry_1d` (3,033 rows) using `AVG/MIN/MAX` for instantaneous metrics and `last(col, ts)` for cumulative energy counters. Extended `baseline_parameters` with `measurement_source_id` and `content_hash`, and derived IST hour-of-week `p10/p50/p90` (`real_power_kw`) + `p05/p50/p95` (`power_factor_pct`) from each source's chronologically first 80% (`BASELINE_MIN_OBS_PER_SLOT = 20`; all 8 non-`DG_1` sources had `168/168` slots populated with `min_slot_obs >= 136`; `DG_1` excluded).
- **Why:** Avoids averaging cumulative energy counters and prevents train/test leakage into the tail 20% evaluation period.

## D2.1 — Exact `NUMERIC` precision preservation & DDL fix for `twin_energy_balance`
- **What:** Created `migrations/004_twin_shadow_state.sql` with exact `NUMERIC(12,4)` / `NUMERIC(16,4)` / `NUMERIC(10,4)` column types copied from `interval_telemetry`. Changed `twin_energy_balance` primary key from `(time)` (as sketched in brief §6.2.1) to `PRIMARY KEY (time, hypothesis)`, and added `PRIMARY KEY (time, measurement_source_id, check_name)` on `twin_checks`.
- **Why:** Storing two hypotheses (`blocks_plus_ltg_excl_ups` and `blocks_plus_ltg_incl_ups`) per timestamp requires `(time, hypothesis)` as PK, and composite PKs ensure idempotent re-runs without duplicate rows.

## D2.2 — Disabling apparent-power checks on PH-01 replay & leaving `active_alarm_count = NULL`
- **What:** Disabled `s_ge_p`, `pf_consistency`, and `s_from_vi` in default replay config (`ENABLE_APPARENT_POWER_CHECKS = False`) while keeping their implementations tested in `tests/test_twin_checks.py`. Left `twin_state.active_alarm_count` as `NULL`.
- **Why:** Empirical profiling (`docs/twin/CHECKS.md`) showed `apparent_power_kva` is `0.0000` on all `229,179` block rows and `NULL` on `MAIN_VCB`/`DG_1`. Similarly, `operational_events.active` is `NULL` on `alarm_history`/`event`/`incident` and only populated on `3` single-day `alarm_status` snapshots (`2026-01-28`), so per-tick active alarm counts across 2025 cannot be established without fabrication.

## D2.3 — Batched replay & `DG_1` `source_ended` semantics
- **What:** `twin/sync/loop.py` processes ticks chronologically and commits batches of `SYNC_BATCH_SIZE = 96` ticks at `speed=0` (flushing every tick when `speed > 0`). When `tick.time > adapter.last_timestamp(source)`, `twin_state.source_status` transitions to `'source_ended'` without altering `data_quality_flag` or raising fail/stale alerts.
- **Why:** Preserves tick-by-tick ordering and check causality while making full 281,987-row replays complete in ~66 s.

