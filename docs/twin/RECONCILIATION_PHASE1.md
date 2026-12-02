# ENTWINE Phase 1 — Telemetry & Feeder Reconciliation Report

_Generated: 2026-12-02T10:35:12.191455+00:00_

All discrepancies are reported transparently and never forced to zero.

## (a) Daily kWh: `interval_telemetry` vs `daily_energy_reports`

| Source Name | Report Days | Matched Counter Days | Mean Report (kWh) | Mean Counter Delta (kWh) | Mean Integrated P*0.25h (kWh) | Mean Abs Diff vs Counter (kWh) | Mean Abs Diff vs Integrated (kWh) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `POWERHOUSE_1.A_BLOCK` | 326 | 316 | 277.31 | 261.63 | 257.22 | 17.1411 | 22.51 |
| `POWERHOUSE_1.B_BLOCK` | 326 | 316 | 289.20 | 272.46 | 268.11 | 16.8039 | 25.71 |
| `POWERHOUSE_1.C_BLOCK` | 326 | 316 | 349.19 | 330.36 | 326.01 | 19.0643 | 30.17 |
| `POWERHOUSE_1.DG_1` | 183 | 15 | 296.61 | 144.55 | 251.47 | 160.1572 | 59.44 |
| `POWERHOUSE_1.D_BLOCK` | 326 | 316 | 146.45 | 138.32 | 135.86 | 9.8657 | 12.26 |
| `POWERHOUSE_1.E_BLOCK` | 326 | 316 | 191.18 | 181.46 | 178.30 | 9.9188 | 16.16 |
| `POWERHOUSE_1.MAIN_VCB` | 317 | 304 | 12690.85 | 11290.63 | 11004.80 | 1646.1440 | 1755.57 |

## (b) Sum of Blocks vs `POWERHOUSE_1.MAIN_VCB`

- Timestamps with `MAIN_VCB` non-null: **31284**
- Timestamps with all 6 blocks (`A, B, C, D, E, LTG`) present: **31119**
- Mean `MAIN_VCB` real power: **466.180 kW**
- Mean sum of 6 blocks (`excl. B_BLOCK_UPS`): **54.661 kW**
- Mean unexplained residual (`MAIN_VCB - 6 blocks`): **411.519 kW** (median **381.530 kW**, range `-69.808` to `1126.651` kW)
- Mean residual (`MAIN_VCB - (6 blocks + B_BLOCK_UPS)`): **405.745 kW**
