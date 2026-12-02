# ENTWINE Digital Twin — Replication Contract Report (R1–R7)

_Generated: 2026-12-02T10:51:25.609229+00:00_

**Overall Status:** `PASS`

## Scope Parity (R5)

- `twin_state` row count: **9** (expected `9`): `PASS`
- Out-of-scope / quarantined rows in `twin_state`: **0** (`PASS`)
- Out-of-scope / quarantined rows in `twin_state_history`: **0** (`PASS`)

## Per-Source Parity (R1–R4, R6–R7)

| Source Name | `ms_id` | Source Rows | Twin Rows | R1 (Count) | R2 (Time) | R3 (Values) | R4 (Latest) | R6 Hash (prefix) | R7 Spot (`n`, seed=42) |
|---|---:|---:|---:|:---:|:---:|:---:|:---:|---|---|
| `POWERHOUSE_1.MAIN_VCB` | 2 | 32584 | 32584 | PASS | PASS | PASS | PASS | `a327361040d1` | PASS (1000) |
| `POWERHOUSE_1.A_BLOCK` | 3 | 33620 | 33620 | PASS | PASS | PASS | PASS | `cd1e42c7044e` | PASS (1000) |
| `POWERHOUSE_1.B_BLOCK` | 4 | 33528 | 33528 | PASS | PASS | PASS | PASS | `1cb80b70b2e9` | PASS (1000) |
| `POWERHOUSE_1.B_BLOCK_UPS` | 5 | 33530 | 33530 | PASS | PASS | PASS | PASS | `b3aa048bda34` | PASS (1000) |
| `POWERHOUSE_1.C_BLOCK` | 6 | 33529 | 33529 | PASS | PASS | PASS | PASS | `0ce962792d72` | PASS (1000) |
| `POWERHOUSE_1.D_BLOCK` | 7 | 33529 | 33529 | PASS | PASS | PASS | PASS | `09b08e2102e3` | PASS (1000) |
| `POWERHOUSE_1.E_BLOCK` | 8 | 33529 | 33529 | PASS | PASS | PASS | PASS | `a961739a7bc5` | PASS (1000) |
| `POWERHOUSE_1.LIGHTING` | 9 | 33528 | 33528 | PASS | PASS | PASS | PASS | `950fe999deea` | PASS (1000) |
| `POWERHOUSE_1.DG_1` | 10 | 14610 | 14610 | PASS | PASS | PASS | PASS | `0c02ae23bfca` | PASS (1000) |
