# ENTWINE Digital Twin — Definition-of-Done Status Audit

Status against Section 12 & Section 8/9 of the Implementation Brief (as of Gate 3b stop):

- [x] **DONE** — Gate 0 clean baseline & IST→UTC fix (`docs/twin/GATE_REPORTS.md`, `tests/test_phase0_fixes.py`, commit `76cd967`)
- [x] **DONE** — Gate 1 unified model, `twin_asset_edges`, caggs & baselines (`registry/resolve.py`, `twin/baseline.py`, `twin/reconcile.py`, `tests/test_phase1_unified.py`, commit `f989df3`)
- [x] **DONE** — Gate 2 shadow state, replay adapter, quality/physics checks, energy balance (`twin/sync/loop.py`, `twin/balance.py`, `twin/parity.py`, `tests/test_twin_parity.py`, commit `7a1d1fa`)
- [x] **DONE** — `docs/twin/REPLICATION_REPORT.md` PASS for R1–R7 across all 9 sources (`python -m twin.parity`)
- [x] **DONE** — Exactly 9 twin assets in `twin_state`; quarantined/empty sources untouched (`tests/test_twin_adapter.py`, `tests/test_twin_parity.py`)
- [x] **DONE** — No fabricated values (`rated_capacity_kw`, `rated_power_kw`, `typical_occupancy`, `health_score`, `active_alarm_count`, `DG_1` baseline & GrCF kept `NULL`/skipped; `docs/twin/DECISIONS.md`)
- [x] **DONE** — Zero-fit cached CAFA/GrCF split, `anomaly_events` episodes, `twin_jobs` async GrCF + GridReason (`models/train_all.py`, `twin/jobs.py`, `tests/test_twin_models.py`, `tests/test_twin_gridreason.py`, commit `91c7e54`)
- [ ] **PARTIAL** — Gate 3 CAFA fairness audit (`models/cafa_fairness_audit.py` has synthetic metrics + real stratified metrics marked `blocked_missing_spec`; needs `separability_ratio = anomaly σ / normal σ`, `injected_fault_benchmark`, `/api/v2/twin/audit/cafa` update, `tests/test_twin_fairness_audit.py` update)
- [ ] **PARTIAL** — API v2 (`api/twin_v2.py` has Phase 2+3 endpoints; missing `POST /api/v2/twin/whatif/pf-correction`, `GET /api/v2/twin/topology`, and `GET /api/v2/twin/anomalies?status=` alias)
- [ ] **TODO** — Gate 4 PF correction what-if (`twin/scenarios/pf_correction.py`, `tests/test_twin_pf_whatif.py`, `POST /api/v2/twin/whatif/pf-correction`)
- [ ] **TODO** — Gate 5 Gradio "Twin" tab (`dashboard/twin_view.py`, mounted into `dashboard/app.py`: live SLD with dashed/solid edges, workbench, energy balance, PF what-if, CAFA audit panel, replay controls)
- [ ] **TODO** — `Running Instructions.md` update with twin CLI, API, and dashboard commands
- [ ] **TODO** — Gate 5 Final Acceptance (`docs/twin/FINAL_ACCEPTANCE.md`, clean replay + determinism + regenerated `REPLICATION_REPORT.md` + full `pytest -q`)

**Counts:** 7 DONE, 2 PARTIAL, 4 TODO (13 tracked items).
