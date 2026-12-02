# ENTWINE Digital Twin — Baseline Snapshot (Phase 0)

**Recorded:** 2026-12-02  
**Branch:** `feature/digital-twin-implementation` (baseline commit `db93a67`)  
**Database:** TimescaleDB (`timescale/timescaledb:latest-pg16`), DB `entwine_twin`, user `entwine_admin`, port `5432`

---

## 1. Migrations Applied at Baseline

| Filename | SHA-256 Prefix | Status |
|---|---|---|
| `001_module2_state_layer.sql` | `1107d3be31cd` | Pre-applied |
| `002_simulated_live_meter.sql` | `cdc04ec95bfb` | Applied in Phase 0.2 |

Note: The live Docker volume also contained 6 empty tables created by the archived abandoned dashboard work (`baseline_cache`, `calendar_event_assets`, `calendar_events`, `investigation_notes`, `investigation_records`, `sim_run_metadata`). All 6 have `0` rows and are left untouched.

---

## 2. `interval_telemetry` Row Counts per `measurement_source_id`

Resolves brief §2.2: `POWERHOUSE_1.A_BLOCK` has **33,620** rows total (`33,528` from `New Tabular Report for report(2).xls` + `92` from `1st_fllor_2026-01-31-11-14-36.csv`). The sum across all 9 curated sources is **281,987** rows.

| `measurement_source_id` | `source_name` | Asset Code | Row Count | Min `ts` (UTC) | Max `ts` (UTC) |
|---:|---|---|---:|---|---|
| 2 | `POWERHOUSE_1.MAIN_VCB` | `PH-01-MAIN-VCB` | 32,584 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 3 | `POWERHOUSE_1.A_BLOCK` | `PH-01-A` | 33,620 | `2024-12-31 18:45:00+00` | `2026-01-31 11:00:00+00` |
| 4 | `POWERHOUSE_1.B_BLOCK` | `PH-01-B` | 33,528 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 5 | `POWERHOUSE_1.B_BLOCK_UPS` | `PH-01-B-UPS` | 33,530 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 6 | `POWERHOUSE_1.C_BLOCK` | `PH-01-C` | 33,529 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 7 | `POWERHOUSE_1.D_BLOCK` | `PH-01-D` | 33,529 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 8 | `POWERHOUSE_1.E_BLOCK` | `PH-01-E` | 33,529 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 9 | `POWERHOUSE_1.LIGHTING` | `PH-01-LTG` | 33,528 | `2024-12-31 18:45:00+00` | `2025-12-31 18:30:00+00` |
| 10 | `POWERHOUSE_1.DG_1` | `PH-01-DG1` | 14,610 | `2024-12-31 18:45:00+00` | `2025-12-24 09:45:00+00` |

Out-of-scope `measurement_sources`:
- `1`: `POWERHOUSE_1.POWERHOUSE_1_INCOMER` (`PH-01-MAIN`) — 0 rows in `interval_telemetry`.
- `11`: `POWERHOUSE_1.FROM_POWERHOUSE_2` — `quarantined`, 0 rows in `interval_telemetry`.
- `12`: `POWERHOUSE_1.TO_POWERHOUSE_2` — `quarantined`, 0 rows in `interval_telemetry`.

---

## 3. Other Table Row Counts at Baseline

| Table | Row Count | Notes |
|---|---:|---|
| `daily_energy_reports` | 2,130 | Across 7 sources (`2025-02-03` to `2025-12-31`) |
| `operational_events` | 345 | `alarm_history`: 149, `alarm_status`: 115, `event`: 48, `incident`: 33 |
| `rejected_records` | 67,057 | All `unresolved_feeder` (`FROM_POWERHOUSE_2` / `TO_POWERHOUSE_2`) |
| `state_telemetry` | 502,920 | `PH-A-MAIN` (meter_id 14), 15 params × 33,528 timestamps (had +5:30 IST→UTC bug pre-0.3) |
| `source_files` | 29 | 28 `done`, 1 `no_data` (`POWERHOUSE_1_INCOMER`) |
| `ingestion_runs` | 6 | Historical ingestion runs |
| `baseline_parameters` | 0 | Empty at baseline |
| `anomaly_events` | 2 | Duplicate rows for `(2025-01-02 08:45:00+00, meter_id=14, CAFA-GrCF)` |
| `simulated_telemetry` | 48 | Existing simulator table |

---

## 4. Baseline Test Run Observations (Pre-Fix vs Post-Phase 0)

Initial `pytest -q` run on unmodified `db93a67` against the live DB reported: `53 passed, 2 failed, 5 errors`:
1. `tests/test_integration.py::TestIntegration::test_register_assets_idempotent`: failed (`conflicts: 6 != 0`) because the DB volume still carried registry mutations from the abandoned `seed_powerhouse1.py` (`PH-01` renamed to `'Powerhouse 1'`, 6 sub-panel `meter_type` values changed to `'consumer'`/`'ups'`, and unreferenced meters `PH-01-DG1`/`PH-01-VCB` inserted). Restoring those registry rows to `seed.sql` / `asset_mapping.csv` resolved `validate_registry.py` and `test_integration.py`.
2. `tests/test_sim_api.py` (5 errors): `TestClient(app)` in `test_block_a_e2e.py` used `scope="session"`, leaving its AnyIO portal/event loop open while `test_sim_api.py` started a second `TestClient(app)`, causing asyncpg cross-loop errors on the shared global `ENGINE`. Fixed via `scope="module"` in `test_block_a_e2e.py` and `NullPool` when `PYTEST_CURRENT_TEST` is set.
3. `tests/test_block_a_e2e.py::TestDashboard::test_fetch_latest_anomaly_returns_live_data`: failed with `ImportError` because `dashboard/app.py` had renamed `fetch_latest_anomaly` to `fetch_state` in commit `9cd5d32`/`2d79ff1` without updating the test. Updated test to call `fetch_state()`.
