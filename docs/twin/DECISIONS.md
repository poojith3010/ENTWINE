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
