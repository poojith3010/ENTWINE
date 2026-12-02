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

## D3.1 — Non-destructive evolution of `anomaly_events` (`migrations/005_twin_intelligence_layer.sql`)
- **What:** Backed up the 2 legacy `PH-A-MAIN` rows to `anomaly_events_legacy_backup`, deduplicated exact duplicate legacy `(time, meter_id, detector_type)` rows before indexing, made `meter_id` and `counterfactual_data` nullable (to support equipment episodes on `PH-01-MAIN-VCB` and `PH-01-DG1` and two-stage CAFA detection → async GrCF explanation), added `anomaly_id`, `measurement_source_id`, `asset_code`, `start_time`, `end_time`, `peak_time`, `severity`, `anomaly_score`, `peak_residual_kw`, `observed_window`, `residual_series`, `causal_graph`, `correlated_event_ids`, `explanation_status`, `model_id`, `status`, and added partial unique index `uq_anomaly_events_episode ON (measurement_source_id, start_time, detector_type)`.
- **Why:** Allows Meters + Equipment episodes and idempotent replay upserts while keeping v1 `/api/v1/telemetry/.../anomaly-window` untouched.

## D3.2 — Per-asset leakage-safe CAFA + GrCF split & `MAIN_VCB` / `DG_1` feature handling
- **What:** Refactored `models/cafa_detector.py` (`fit_cafa` / `score_cafa`) and `models/grcf_explainer.py` (`fit_grcf` / `explain_with_model`), keeping legacy `run_cafa_detection` / `explain_anomaly` wrappers numerically identical for simulator tests. `models/train_all.py` trains strictly on the chronologically earliest `80%` split of each source (`BASELINE_TRAIN_FRAC = 0.80`), excludes `apparent_power_kva` from GrCF features on `PH-01-MAIN-VCB` and `PH-01-DG1` (where it is 100% `NULL`) instead of imputing `0.0`, and records caveats in `model_registry.metrics`.
- **Why:** `PH-01-DG1` has only `263/11,688` non-null training rows (`167` after `lag=96` and only `1` contiguous run `>= 16` steps which overlaps CAFA flags), so CAFA (`cafa-v1`) is trained and registered for `PH-01-DG1`, while GrCF (`grcf-v1`) is explicitly skipped (`grcf_model_id = None`) rather than fabricating continuous windows.

## D3.3 — GridReason observed-vs-counterfactual semantics & CAFA fairness audit status
- **What:** Updated `models/gridreason_llm.py::calculate_state_deltas` to accept optional `observed` and `feature_names` so Phase 3 episodes compute true `delta = observed_mean - counterfactual_mean` (while preserving single-arg behavior for `validation/sim_pipeline.py`), and included linked `operational_events` within `±30 min` without inventing physical equipment faults. Built `models/cafa_fairness_audit.py` with a parameterized synthetic calculator (`compute_fairness_metrics`) plus stratified real-data evaluation (`overall`, `workhours_ist`, `off_hours_ist`, and train-tercile load bands), explicitly recording `status = 'blocked_missing_spec'` (`rho = NULL`, `applicable = NULL`) for real sources because `ρ > 1` formula, `Fault A`/`Fault B`, and the `F1 = 0.9524` dataset/seed do not exist in the repository (§11 #1 & #2).
- **Why:** Enforces Brief §3 Principle 1 ("Unknown is better than fabricated") and §11 Stop-and-Ask rules.

## D3.4 — Research notebook-to-repo mapping & differences (`docs/twin/NOTEBOOK_SPEC.md`)
- **What:** Extracted full specifications from [cafa-kct-powerhouse.ipynb](file:///c:/Users/Vijey/Documents/ENTWINE/cafa-kct-powerhouse.ipynb) (18 cells) and [grcf-kct-powerhouse.ipynb](file:///c:/Users/Vijey/Documents/ENTWINE/grcf-kct-powerhouse.ipynb) (41 cells):
  - **Component naming:** `Documents/kct_digital_twin_poc.html` uses `"GridReason"` for anomaly detection (`F1 = 0.9524`) and `"CAFA"` for `ρ = 1.34` fairness auditing (`Fault A` 95% vs `Fault B` 4%). In code, `cafa-kct-powerhouse.ipynb` contains both `XGBRegressor + IsolationForest/LOF` detection (`models/cafa_detector.py`, `CAFA-IF F1 = 0.2368` on `A_BLOCK`) and $\chi^2$ / `anomaly_source` fairness (`power_zscore` recall `0.95` vs `freq_deviation` `0.04`), while `models/gridreason_llm.py` is the text formatter. Existing repo names are preserved.
  - **Separability (`sep` vs `rho`):** CAFA Cell 01 L284–289 & Cell 02 L310–315 define `sep = r_a.std() / r_n.std()` (`anomaly σ / normal σ`, yielding `7.88×` on `A_BLOCK`, `0.95×` on `E_BLOCK`) using ground-truth `anomaly` labels; neither notebook defines symbol `ρ`, `1.34`, or an `if sep > 1` gate.
  - **GrCF differences:** `grcf-kct-powerhouse.ipynb` Cell 40 (v5.7) uses 16 lag/calendar features, `EPOCHS_DIFF=40`, `LAMBDA_RECON=0.5`, `LAMBDA_VALID=0.5` (with trained AE + 95th-pctile threshold), `LAMBDA_SPARSE=0.1`, and `GRANGER_LOSS_CLAMP=0.05`; `models/grcf_explainer.py` uses 10 electrical+calendar features, `EPOCHS_DIFF=30`, `LAMBDA_RECON=0.2`, and omits AE validity and L1 sparsity penalties.
- **Why:** Documents exact provenance per Gate 3b Step 1 without guessing or renaming existing modules.

## D4.1 — `power_factor_pct` unit/sign convention in PF correction (`twin/scenarios/pf_correction.py`)
- **What:** Verified across all 9 sources in `twin_state_history`: `power_factor_pct` uses percent `[-99.90, +99.9999]`. Positive lagging values `0 < power_factor_pct <= 100` convert to `PF_before = power_factor_pct / 100.0`; negative/zero values (leading/export PF on block panels), `> 100`, `NULL`, or `real_power_kw < 0` are excluded and itemized in `excluded` with exact reasons instead of being filled or rectified.
- **Why:** Shunt capacitive kVAR compensation (`Q_cap = P * (tan φ₁ − tan φ₂)`) applies strictly to positive lagging loads; never fabricates values.

## D3.5 — Internal injected-fault benchmark configuration (`models/cafa_fairness_audit.py`, `twin/config.py`)
- **What:** Replaced `blocked_missing_spec` in `cafa_audit_results`:
  - `separability_ratio = anomaly σ / normal σ` matches `cafa-kct-powerhouse.ipynb` Cell 01 L284–289 & Cell 02 L310–315. Real unlabelled Powerhouse 1 data uses `status = 'stratified_summary_only'` (`rho = NULL`, `applicable = NULL`) because `interval_telemetry` lacks ground-truth labels and rule-derived labels are excluded.
  - Added an internal in-memory `injected_fault_benchmark` (`BENCHMARK_SEED = 42`, `5` blocks × `8` intervals = `40` intervals on the chronologically last `20%` holdout, skipping `PH-01-DG1` due to intermittent operation). Because the notebooks do not define injection magnitudes, three explicit chosen levels per tag are set in `twin/config.py`: `power_zscore` `(1.5, 2.5, 4.0)` scaling power & current/apparent power consistently, `freq_deviation` `(0.5, 1.5, 3.0)` Hz shift, and `poor_pf` `(0.75, 0.55, 0.35)` multiplicative PF drop raising current/apparent power inversely.
- **Why:** Provides reproducible, leakage-free sensitivity & separability diagnostics without claiming equivalence to POC `F1 = 0.9524` or `ρ = 1.34`.


