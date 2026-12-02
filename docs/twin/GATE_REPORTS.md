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

---

## Gate 3 — Intelligence Integration (CAFA, GrCF, GridReason, Audit)

- **Date:** 2026-12-02
- **Status:** **TECHNICAL PASS / BLOCKED ON §11 #1 & #2 FOR REAL `ρ` & `Fault A/B` AUDIT**
- **What was done:**
  1. Applied `migrations/005_twin_intelligence_layer.sql` (`model_registry`, evolved `anomaly_events` with `anomaly_events_legacy_backup`, `twin_jobs`, `cafa_audit_results`).
  2. Split `fit` from `predict` in `models/cafa_detector.py` and `models/grcf_explainer.py`, added `models/registry.py` and `models/train_all.py`, and trained + registered cached models on the first `80%` split of each source (`artifacts/models/<asset_code>/<version>/`, SHA-256 + HEAD SHA).
  3. Fixed `models/gridreason_llm.py` to compute observed-vs-counterfactual deltas (`observed_mean - counterfactual_mean`) and link overlapping `operational_events` (`±30 min`) without inventing equipment faults.
  4. Integrated `CachedCafaScorer` (`twin/sync/scoring.py`) into `twin/sync/loop.py`, grouping consecutive flags (`gap <= 1800s`) into `anomaly_events` episodes and queueing top `GRCF_TOP_N = 5` GrCF jobs per GrCF-enabled asset into `twin_jobs`.
  5. Implemented async `twin/jobs.py` (`python -m twin.worker jobs`), refactored `models/orchestrator.py` to prefer cached models, added Phase 3 v2 endpoints (`/anomalies`, `/anomalies/{id}`, `/anomalies/{id}/explain`, `/jobs/{job_id}`, `/models`, `/audit/cafa`) to `api/twin_v2.py`, and built `models/cafa_fairness_audit.py`.
- **Gate 3 measured results:**
  - `python -m models.train_all`: registered `9` active CAFA (`cafa-v1`) models (OOS MAE `0.178`–`1.130 kW` across blocks, `15.131 kW` on `PH-01-MAIN-VCB`, `3.741 kW` on `PH-01-DG1`) and `8` active GrCF (`grcf-v1`) models (`PH-01-MAIN-VCB` omits all-null `apparent_power_kva`; `PH-01-DG1` GrCF skipped cleanly with 0 unflagged 16-step non-null windows).
  - Full replay (`python -m twin.worker replay`): `33,835` ticks, `281,987` rows in `480.56s`; `259,980` ticks scored with **zero `fit_cafa` calls** at **`1.594 ms/tick`** (`<< 1s`); **`5,256` episodes** upserted across all 9 sources (`100%` with 16-step `observed_window`); `40` GrCF jobs queued (`8` assets × `5`).
  - `python -m twin.worker jobs --once`: **`40/40` GrCF jobs succeeded (`failed = 0`)** with Granger causal graphs (`16`–`20` edges) and GridReason explanations (`191`–`206` chars) stored on `anomaly_events`.
  - `python -m models.cafa_fairness_audit`: persisted `54` stratified out-of-sample rows across all `9` sources (`status = 'blocked_missing_spec'`).
  - `python -m pytest -q`: **`92 passed`** in `111.47s` (all pre-existing + simulator + Phases 0–3 tests).
- **Section 11 Stop-and-Ask blockers before moving to Phase 4 / closing real-data CAFA audit:**
  1. **§11.1 — Separability metric `ρ > 1` and `Fault A` / `Fault B` (`models/cafa_fairness_audit.py`):** Neither the notebooks (`cafa-kct-powerhouse.ipynb`, `grcf-kct-powerhouse.ipynb` do not exist in the repo or git history) nor the design docs define the mathematical formula for `ρ > 1` or which curated events/sources constitute `Fault A` vs `Fault B`. Currently real-data audit rows write `status = 'blocked_missing_spec'` with `rho = NULL`. Confirm either the exact `ρ` formula and fault-group definitions, or confirm leaving real-data `cafa_audit_results` in stratified summary / `blocked_missing_spec` mode.
  2. **§11.2 — Baseline claim `F1 = 0.9524`:** The labeled dataset and random seed cited for `F1 = 0.9524` are not in the repository. Confirm if a curated ground-truth dataset will be supplied, or confirm omitting F1 verification on unlabelled Powerhouse 1 data.

---

## Gate 3b — Notebook Spec Extraction & STOP CONDITION Triggered

- **Date:** 2026-12-02
- **Status:** **STOPPED AT STEP 1 (STOP CONDITION TRIGGERED)**
- **Notebooks inspected:** `cafa-kct-powerhouse.ipynb` (18 cells) and `grcf-kct-powerhouse.ipynb` (41 cells); full findings recorded in `docs/twin/NOTEBOOK_SPEC.md` and `docs/twin/DECISIONS.md` (`D3.4`).
- **Exact missing items & cell references triggering STOP CONDITION:**
  1. **Annotated ground-truth Kaggle CSVs missing from repo:**
     - `cafa-kct-powerhouse.ipynb` loads `/kaggle/input/datasets/preethig90/kct-annotated-powerhouse/POWERHOUSE_1.<SOURCE>_2025_ENERGY REPORT_annotated.csv` (Cell 00 output L1–L12; Cell 01 L66 & L88; Cell 02 L71; Cells 04, 06, 08, 10, 12, 14, 16) with ground-truth columns `anomaly` and `anomaly_source`.
     - `grcf-kct-powerhouse.ipynb` loads `/kaggle/input/datasets/preethignanaprakasam/kct-annotated-powerhouse/POWERHOUSE_1.<SOURCE>_2025_ENERGY REPORT_annotated.csv` (Cell 00 output; Cell 01 L128; Cells 03–40).
     - **Verified absent:** Zero `*_annotated.csv` files exist anywhere in `c:\Users\Vijey\Documents\ENTWINE`. Consequently, CAFA's ground-truth `sep = r_a.std() / r_n.std()` (`7.88×` on `A_BLOCK`), per-`anomaly_source` recall (`power_zscore = 0.95` vs `freq_deviation = 0.04`), $\chi^2$ fairness tables, and supervised F1 evaluation cannot be executed or reproduced against the notebook datasets without inventing labels.
  2. **`F1 = 0.9524` dataset, model, and seed missing from BOTH notebooks:**
     - Searching both notebooks yields **0 occurrences** of `0.9524` (`9524`).
     - In `cafa-kct-powerhouse.ipynb`, `A_BLOCK` achieves `CAFA-IF F1 = 0.2368` (`AUC = 0.7851`, `Naive-IF F1 = 0.2662`, Cell 01/02 output), peaking at `Naive-IF F1 = 0.4855` / `CAFA-IF F1 = 0.3776` (`TO_POWERHOUSE_2`, Cell 16 output).
     - In `grcf-kct-powerhouse.ipynb`, best detector `RuleGap+AE` achieves `F1 = 0.6144` (`AUC = 0.9112`, `A_BLOCK`, Cell 01/03) and `F1 = 0.6219` (`AUC = 0.9511`, `TO_POWERHOUSE_2`, Cell 38).
     - `0.9524` appears **only** in `Documents/kct_digital_twin_poc.html` L218–219 under the `GridReason` card; no GridReason classification notebook, dataset, or seed exists in the repo.
  3. **`ρ = 1.34` and programmatic `ρ > 1` gate absent from both notebooks:**
     - `Documents/kct_digital_twin_poc.html` L241–243 cites `ρ = 1.34` and `ρ > 1` applicability. `cafa-kct-powerhouse.ipynb` Cell 01 L284–289 & Cell 02 L310–315 compute `sep = r_a.std() / r_n.std()` (`anomaly σ / normal σ`) with ground-truth `anomaly` labels (`0.95×` on `E_BLOCK`, `7.88×` on `A_BLOCK`), and never define symbol `ρ`, `1.34`, or a threshold gate in code.
- **Stop Decision:** Per Step 1 STOP CONDITION and Efficiency Rule 11, execution is halted here before Step 2/Step 3/Phase 4 so no ground-truth labels, `ρ` threshold, or `F1 = 0.9524` claims are approximated or guessed.

## Gate 3 Final Resolution — Injected-Fault Benchmark & Audit Replacement

- **Date:** 2026-12-02
- **Final Gate 3 Status:** **PASS** (POC `F1 = 0.9524` and `ρ = 1.34` / equivalence with `separability_ratio` retired as unverified POC claims since external Kaggle `*_annotated.csv` and GridReason notebook are unavailable).
- **Benchmark execution (`python -m models.cafa_fairness_audit`):**
  - Persisted `127` rows in `cafa_audit_results`: `54` real-data `stratified_summary_only` rows (`rho=NULL, applicable=NULL`), `72` `injected_fault_benchmark` rows (`8` continuous sources × `3` fault tags × `3` chosen magnitudes, `BENCHMARK_SEED = 42`), and `1` `skipped_intermittent` row (`PH-01-DG1`).
  - *Internal injected-fault validation on KCT Powerhouse 1 data. Not comparable to the POC's F1 = 0.9524. Injected faults are easier than real faults; results are likely optimistic and depend on chosen magnitudes.*
  - Targeted tests (`pytest tests/test_twin_fairness_audit.py -q`): **3 passed**.

---

## Gate 5 — API v2 Completion, Live SLD View, & Final Acceptance

- **Date:** 2026-12-02
- **Status:** **PASS**
- **What was done:**
  1. Completed §8 API v2 in `api/twin_v2.py` (`GET /api/v2/twin/topology` returning all 9 nodes + 7 `twin_asset_edges` with `confirmed` flags, plus `?status=` filter on `GET /api/v2/twin/anomalies`).
  2. Built `dashboard/twin_view.py` and mounted `"Digital Twin (Powerhouse 1)"` tab into `dashboard/app.py`: live NetworkX + Plotly SLD (`confirmed=False` dashed edges, status-only node colours), live `twin_state` table, replay start/stop/speed controls with 2.5s auto-refresh, asset workbench, system energy balance, advisory PF correction, and CAFA benchmark table.
  3. Updated `Running Instructions.md` and ran full Gate 5 verification (`docs/twin/FINAL_ACCEPTANCE.md`).
- **Gate 5 measured results:**
  - `python -m ingestion.migrate --all`: 5/5 migrations verified.
  - `python -m twin.reconcile`: `2,130` daily report comparisons, `31,284` `MAIN_VCB` intervals reconciled.
  - Replay #1 (`speed=0 --batch-size 384`): `33,835` ticks, `281,987` rows in `212.46s`; cached CAFA scoring `259,980` ticks at `0.6249 ms/tick`.
  - Replay #2 (`speed=0 --batch-size 384`): `33,835` ticks, `281,987` rows in `215.13s`; **R6 hashes identical across all 9 sources**.
  - `python -m twin.parity`: **PASS for R1–R7 on all 9 sources** (`docs/twin/REPLICATION_REPORT.md`).
  - Live `uvicorn` + worker + SLD probe: `/state` (`9` assets), `/history` pagination, `/sync/start` (`0.010s`), `/stream` SSE, `/topology` (`9` nodes, `7` edges), `/whatif/pf-correction` (`advisory=True`), `/audit/cafa`, async GrCF jobs (`0.7371s` mean job latency across `363` completed jobs), and SLD rendering all **PASS**.
  - `python -m pytest -q`: **`99 passed`** in `113.12s` (0 failed, 0 errors).

---

## Gate 4 — Advisory What-If: Power-Factor Correction

- **Date:** 2026-12-02
- **Status:** **PASS**
- **What was done:** Implemented stateless pure function `twin/scenarios/pf_correction.py::compute_pf_correction`, `POST /api/v2/twin/whatif/pf-correction` in `api/twin_v2.py`, and `tests/test_twin_pf_whatif.py`. Every response is tagged `advisory: true, persisted: false` with excluded `NULL` / non-positive-PF intervals itemized.
- **Gate 4 checks:** `pytest tests/test_twin_pf_whatif.py -q`: analytic case (`P=100 kW, PF 0.80 -> 0.95` → `S=125 -> 105.263 kVA`, `Q_cap=42.13 kvar`), `target_pf` validation, and real `PH-01-A` interval run (`2025-05-01`) **PASS**.
