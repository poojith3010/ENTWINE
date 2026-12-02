"""Central configuration for ENTWINE digital twin parameters and thresholds.

All thresholds and operational defaults live here and are documented in
``docs/twin/CHECKS.md`` and ``docs/twin/DECISIONS.md``.
"""

from __future__ import annotations

import os
from typing import Final

# ── Ingestion / Replay cadence ────────────────────────────────────────────────
NOMINAL_INTERVAL_SEC: Final[int] = 900  # 15-minute SCADA interval
SYNC_BATCH_SIZE: Final[int] = int(os.getenv("TWIN_SYNC_BATCH_SIZE", "96"))  # ~1 replayed day per commit

# ── Baseline derivation (Phase 1.5) ───────────────────────────────────────────
BASELINE_TRAIN_FRAC: Final[float] = 0.80
BASELINE_MIN_OBS_PER_SLOT: Final[int] = 20
BASELINE_SOURCE_TAG: Final[str] = "derived:baseline_engine:v1"
BASELINE_EXCLUDED_SOURCES: Final[frozenset[str]] = frozenset({"POWERHOUSE_1.DG_1"})

# ── Intelligence / Episode & Job settings (populated/refined in Phase 2–3) ────
EPISODE_GAP_TOLERANCE_SEC: Final[int] = int(os.getenv("TWIN_EPISODE_GAP_SEC", "1800"))
GRCF_TOP_N: Final[int] = int(os.getenv("TWIN_GRCF_TOP_N", "5"))
MODEL_LOOKBACK_ROWS: Final[int] = 672  # 7 days @ 15-min cadence (CAFA power_roll_7d)
