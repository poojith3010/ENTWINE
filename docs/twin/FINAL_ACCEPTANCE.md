# ENTWINE Digital Twin — Final Acceptance Report

**Date:** 2026-12-02
**Branch:** `feature/digital-twin-implementation`

## 1. Command & Check Results

| Check / Command | Outcome | Measured Details |
|---|---|---|
| `python -m ingestion.migrate --all` | **PASS** | Migrations `001`–`005` applied cleanly and idempotently (`schema_migrations` verified). |
| `python -m twin.reconcile` | **PASS** | `2,130` daily energy comparisons; `31,284` `MAIN_VCB` intervals (`466.180 kW` mean vs `54.661 kW` 6-block sum, unexplained residual `411.519 kW`). |
| `python -m twin.worker replay --speed 0 --batch-size 384` (Run 1) | **PASS** | `33,835` ticks, `281,987` rows, `22,808` check rows, `65,796` energy balance rows in **`212.46s`**. Cached CAFA scored `259,980` ticks in `162.47s` (**`0.6249 ms/tick`**), `5,266` episodes upserted, `40` GrCF jobs queued. |
| `python -m twin.parity` | **PASS** | **PASS for R1–R7 across all 9 sources** (`1,000/1,000` raw XLS/CSV spot checks each; `R5 scope parity = True`; `docs/twin/REPLICATION_REPORT.md`). |
| `python -m twin.worker replay --speed 0 --batch-size 384` (Run 2) | **PASS** | `33,835` ticks, `281,987` rows in **`215.13s`**; R6 content hashes bit-for-bit identical across all 9 sources. |
| `twin_jobs` async GrCF + GridReason worker | **PASS** | `363` completed jobs (`status='done'`) observed in DB; mean job latency **`0.7371s`** (`finished_at - started_at`). |
| Live `uvicorn` + Gradio Twin Tab SLD probe | **PASS** | `/state` (`9` assets), `/history` pagination, `/sync/start` (`0.010s`), `/stream` SSE, `/topology` (`9` nodes, `7` edges `confirmed=False`), `/whatif/pf-correction` (`advisory=True`), `/audit/cafa`, async `POST /explain` → worker → `done`, and `refresh_twin_overview()` SLD traces (`9` nodes, dashed edges) all verified. |
| `python -m pytest -q` (full suite after final edit) | **PASS** | **`99 passed`** in `113.12s` (0 failed, 0 errors). |

---

## 2. Unverified POC Claims & Exceptions (Preserved Explicitly)

1. **`F1 = 0.9524` (`Documents/kct_digital_twin_poc.html` L218–219):** Cannot be verified or reproduced (`*_annotated.csv` Kaggle inputs and any GridReason classification notebook are permanently absent from the repository; `cafa-kct-powerhouse.ipynb` prints `CAFA-IF F1 = 0.2368` on `A_BLOCK`, `grcf-kct-powerhouse.ipynb` prints `RuleGap+AE F1 = 0.6144` on `A_BLOCK`).
2. **`ρ = 1.34` (`Documents/kct_digital_twin_poc.html` L241–243) & equivalence with `separability_ratio`:** Neither notebook defines symbol `ρ`, `1.34`, or a programmatic `> 1` gate; `cafa-kct-powerhouse.ipynb` defines `sep = anomaly σ / normal σ` on ground-truth labels. Real Powerhouse 1 telemetry has no ground-truth labels and reports stratified summaries only (`status = 'stratified_summary_only'`).
3. **Internal injected-fault benchmark (`cafa_audit_results`, `status = 'injected_fault_benchmark'`):** *Internal injected-fault validation on KCT Powerhouse 1 data. Not comparable to the POC's F1 = 0.9524. Injected faults are easier than real faults; results are likely optimistic and depend on chosen magnitudes.* `PH-01-DG1` is skipped (`skipped_intermittent`) due to ~2.6% non-null intermittent cadence.
4. **Deferred / `NULL` unknowns:** `health_score`, `rated_capacity_kw`, `rated_power_kw`, `typical_occupancy`, `active_alarm_count`, `PH-01-DG1` baseline & GrCF model, and unverified `twin_asset_edges.confirmed` stay `NULL`/`FALSE`.
