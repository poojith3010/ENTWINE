# ENTWINE Digital Twin — Quality & Physics Checks Specification

Every check threshold in `twin/config.py` is derived from empirical profiling of the `281,987` curated rows across the nine in-scope sources in `interval_telemetry`. Checks **flag** anomalies/quality issues (`twin_checks` + `data_quality_flag`) and **never modify** replicated values. Checks whose required inputs are `NULL` are recorded as `skipped` (never `fail`).

---

## 1. Verified Data Semantics

1. **`power_factor_pct` units & sign:** Stored in `%` (`[-100.0, +100.0]`), observed range `[-99.9000, +99.9999]`. Negative values follow the IEC/Schneider signed PF convention (leading/capacitive PF vs lagging/inductive PF), confirmed across all 7 blocks (`MAIN_VCB` and `DG_1` observed strictly positive).
2. **`apparent_power_kva` availability:** Across all 7 block meters (`229,179` non-null rows), `apparent_power_kva` is identically `0.0000` (unpopulated logger channel). Across `MAIN_VCB` and `DG_1`, `apparent_power_kva` is `NULL` (`0` non-null rows). `apparent_energy_kvah` is `NULL` across all 9 sources. Consequently, `s_ge_p`, `pf_consistency`, and `s_from_vi` are **disabled in default replay configuration** (`ENABLE_APPARENT_POWER_CHECKS = False`), while implemented and unit-tested for synthetic/future telemetry with valid `apparent_power_kva`.
3. **`real_energy_kwh` counter semantics:** Verified cumulative non-decreasing across all 9 sources (`0` negative steps across `281,987` rows). Minimum/maximum range e.g. `A_BLOCK`: `612,573.18 → 706,043.33 kWh`; `MAIN_VCB`: `4,558,356.65 → 8,725,504.98 kWh`.
4. **`operational_events` "active" semantics:** Inspected all `345` rows:
   - `alarm_history` (`149`), `event` (`48`), `incident` (`33`): `active` is `NULL` on all rows.
   - `alarm_status` (`115` rows): `9` `active = True`, `106` `active = False` — all from `3` point-in-time snapshot exports (`2026-01-28`), and `6` of the `9` active rows have `device_name = 'VIP.DDD'` (`measurement_source_id = NULL`).
   - Conclusion: per-tick `active_alarm_count` cannot be established across the historical replay window, so `twin_state.active_alarm_count` remains `NULL` (no fabricated counts).

---

## 2. Check Definitions, Empirical Distributions, and Thresholds

| Check | Status on PH-01 | Empirical Distribution (`interval_telemetry`) | Chosen Threshold & Rationale |
|---|---|---|---|
| `gap` | **Enabled** | `156..172` non-900s intervals per source (`min=755s`, `max=2,569,500s`) | `warn` if `\|Δt - 900\| > 60s` and `Δt ≤ 3600s`; `fail` if `Δt > 3600s`. Sets `data_quality_flag = 'gap'`. |
| `physical_range` | **Enabled** | `S < 0`: 0; `\|PF\| > 100`: 0; `f < 0`: 0; `f == 0`: 15 rows; `V_LL == 0`: 3 rows; `V < 0`: 0 | `fail` if `S < 0`, `\|PF\| > 100`, `f < 0`, `V_LL < 0`, or `V_LN < 0`. `warn` if `f == 0` or `V_LL == 0` while `P > 0` or `I > 0`. |
| `s_ge_p` | **Disabled** (`ENABLE_APPARENT_POWER_CHECKS=False`) | `S == 0.0` on all `229,179` block rows; `NULL` on `MAIN_VCB`/`DG_1` | Disabled on PH-01 due to unpopulated `S` channel. When enabled: `fail` if `\|P\| - S > 0.5 kVA`. |
| `pf_consistency` | **Disabled** (`ENABLE_APPARENT_POWER_CHECKS=False`) | `0` rows with `S > 0.1` | Disabled on PH-01 due to unpopulated `S` channel. When enabled (`S > 0.1`): `warn` if `\|\|P\|/S - \|PF\|/100\| > 0.05`, `fail` if `> 0.15`. |
| `s_from_vi` | **Disabled** (`ENABLE_APPARENT_POWER_CHECKS=False`) | `0` rows with `S > 0.1` | Disabled on PH-01 due to unpopulated `S` channel. When enabled (`S > 0.1`): `warn` if rel diff `> 0.15`, `fail` if `> 0.30`. |
| `phase_power_sum` | **Enabled** | `n=260,810`: `\|Pa+Pb+Pc - P\|` p50=`2.40 kW` (`rel=0.29`), p95=`26.79 kW` (`rel=1.51`), p99=`73.29 kW` (`rel=2.03`), max=`500.11 kW` | `warn` if `abs > 10.0 kW` and `rel > 1.50` (~p95 tail); `fail` if `abs > 50.0 kW` and `rel > 2.50` (~p99+ desync tail). |
| `current_avg` | **Enabled** | `n=260,819`: `\|Iavg - mean(Ia,Ib,Ic)\|` p50=`0.00 A`, p95=`0.024 A` (`rel=0.0019`), p99=`0.458 A` (`rel=0.0217`), p99.9=`3.09 A` (`rel=0.1355`), max=`38.32 A` | `warn` if `abs > 0.5 A` and `rel > 0.02` (~p99); `fail` if `abs > 5.0 A` and `rel > 0.10` (~p99.9). |
| `phase_imbalance` | **Enabled** | `n=260,725` (`Imean > 0.5 A`): `max\|I-mean\|/mean` p50=`0.240`, p95=`1.000`, p99=`1.335`, p99.9=`1.570`, max=`2.000` | `warn` if `imbalance > 1.00` (> p95); `fail` if `imbalance > 1.50` (> p99.5). Skipped if `Imean ≤ 0.5 A`. |
| `energy_counter` | **Enabled** | `neg_steps = 0` across all 9 sources. On 15-min steps: `\|ΔE - P_avg*0.25h\|` p99=`0.20..3.67 kWh` (blocks), `22.88 kWh` (`MAIN_VCB`), `24.83 kWh` (`DG_1`) | `fail` if `ΔE < -0.01 kWh`; `warn` if `Δt = 900s` and `\|ΔE - P_avg*0.25h\| > max(5.0, 0.25 * max(\|P_avg\|*0.25, 1.0))` kWh. |
