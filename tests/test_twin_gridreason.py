"""Tests for Phase 3 GridReason observed-vs-counterfactual deltas and alerts."""

from __future__ import annotations

import numpy as np
import pandas as pd

from models.gridreason_llm import (
    FEATURE_NAMES,
    MAX_ALERT_LENGTH,
    AnomalyEvent,
    build_deterministic_alert,
    calculate_state_deltas,
)


def test_gridreason_uses_observed_minus_counterfactual_delta() -> None:
    observed = np.zeros((16, len(FEATURE_NAMES)), dtype=float)
    counterfactual = np.zeros((16, len(FEATURE_NAMES)), dtype=float)

    # Set real_power_kw (index 0): observed = 150.0, counterfactual = 100.0 -> delta = +50.0 (+50%)
    observed[:, 0] = 150.0
    counterfactual[:, 0] = 100.0
    # Set voltage_ll_avg_v (index 9): observed = 400.0, counterfactual = 415.0 -> delta = -15.0
    observed[:, 9] = 400.0
    counterfactual[:, 9] = 415.0

    deltas = calculate_state_deltas(
        counterfactual,
        observed=observed,
        feature_names=FEATURE_NAMES,
    )
    by_feat = {d.feature: d for d in deltas}
    assert by_feat["real_power_kw"].observed == 150.0
    assert by_feat["real_power_kw"].counterfactual == 100.0
    assert by_feat["real_power_kw"].delta == 50.0
    assert abs(by_feat["real_power_kw"].relative_percent - 50.0) < 1e-4

    assert by_feat["voltage_ll_avg_v"].delta == -15.0

    event = AnomalyEvent(
        event_time=pd.Timestamp("2025-05-01T10:00:00Z"),
        meter_id=None,
        asset_code="PH-01-MAIN-VCB",
        detector_type="CAFA",
        counterfactual_data=counterfactual,
        observed_window=observed,
        linked_events=("Breaker Trip",),
    )
    alert = build_deterministic_alert(event, deltas)
    assert len(alert) <= MAX_ALERT_LENGTH
    assert "asset=PH-01-MAIN-VCB" in alert
    assert "real_power_kw +50.0000 (+50.00%)" in alert
    assert "Breaker Trip" in alert
    assert "requires operator review." in alert


def test_gridreason_legacy_single_arg_backwards_compatible() -> None:
    cf = np.ones((16, len(FEATURE_NAMES)), dtype=float) * 10.0
    deltas = calculate_state_deltas(cf)
    assert len(deltas) == len(FEATURE_NAMES)
    assert all(d.delta == 0.0 for d in deltas)
