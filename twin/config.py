"""Central configuration for ENTWINE digital twin parameters and thresholds.

All thresholds and operational defaults live here and are documented in
``docs/twin/CHECKS.md`` and ``docs/twin/DECISIONS.md``.
"""

from __future__ import annotations

import os
from typing import Final

# ── Ingestion / Replay cadence ────────────────────────────────────────────────
NOMINAL_INTERVAL_SEC: Final[int] = 900  # 15-minute SCADA interval
INTERVAL_TOLERANCE_SEC: Final[float] = 60.0  # +/- 60s around nominal 900s
GAP_FAIL_SEC: Final[float] = 3600.0  # > 1h gap flagged as fail-level gap
SYNC_BATCH_SIZE: Final[int] = int(os.getenv("TWIN_SYNC_BATCH_SIZE", "96"))  # ~1 replayed day per commit

# ── Baseline derivation (Phase 1.5) ───────────────────────────────────────────
BASELINE_TRAIN_FRAC: Final[float] = 0.80
BASELINE_MIN_OBS_PER_SLOT: Final[int] = 20
BASELINE_SOURCE_TAG: Final[str] = "derived:baseline_engine:v1"
BASELINE_EXCLUDED_SOURCES: Final[frozenset[str]] = frozenset({"POWERHOUSE_1.DG_1"})

# ── Quality & Physics checks (Phase 2.4; rationale in docs/twin/CHECKS.md) ────
# Apparent power checks are disabled by default on PH-01 replay because
# apparent_power_kva is 0.0 across all 7 blocks and NULL on MAIN_VCB/DG_1.
ENABLE_APPARENT_POWER_CHECKS: Final[bool] = False
S_GE_P_TOL_KVA: Final[float] = 0.5
PF_CONSISTENCY_WARN_TOL: Final[float] = 0.05
PF_CONSISTENCY_FAIL_TOL: Final[float] = 0.15
S_FROM_VI_WARN_REL: Final[float] = 0.15
S_FROM_VI_FAIL_REL: Final[float] = 0.30

PHASE_POWER_SUM_WARN_ABS_KW: Final[float] = 10.0
PHASE_POWER_SUM_WARN_REL: Final[float] = 1.50
PHASE_POWER_SUM_FAIL_ABS_KW: Final[float] = 50.0
PHASE_POWER_SUM_FAIL_REL: Final[float] = 2.50

CURRENT_AVG_WARN_ABS_A: Final[float] = 0.5
CURRENT_AVG_WARN_REL: Final[float] = 0.02
CURRENT_AVG_FAIL_ABS_A: Final[float] = 5.0
CURRENT_AVG_FAIL_REL: Final[float] = 0.10

PHASE_IMBALANCE_MIN_MEAN_A: Final[float] = 0.5
PHASE_IMBALANCE_WARN: Final[float] = 1.00
PHASE_IMBALANCE_FAIL: Final[float] = 1.50

ENERGY_COUNTER_ROLLBACK_TOL_KWH: Final[float] = 0.01
ENERGY_STEP_WARN_ABS_KWH: Final[float] = 5.0
ENERGY_STEP_WARN_REL: Final[float] = 0.25

# ── Intelligence / Episode & Job settings (Phase 3) ───────────────────────────
EPISODE_GAP_TOLERANCE_SEC: Final[int] = int(os.getenv("TWIN_EPISODE_GAP_SEC", "1800"))
GRCF_TOP_N: Final[int] = int(os.getenv("TWIN_GRCF_TOP_N", "5"))
MODEL_LOOKBACK_ROWS: Final[int] = 672  # 7 days @ 15-min cadence (CAFA power_roll_7d)

# ── Injected-fault CAFA benchmark settings (Phase 3b; internal only, not paper) ─
BENCHMARK_SEED: Final[int] = 42
BENCHMARK_FAULT_MAGNITUDES: Final[dict[str, tuple[float, float, float]]] = {
    "power_zscore": (1.5, 2.5, 4.0),       # multiplicative power spike scale factors
    "freq_deviation": (0.5, 1.5, 3.0),     # +/- Hz shift from grid nominal
    "poor_pf": (0.75, 0.55, 0.35),         # multiplicative drop factor on lagging PF
}
