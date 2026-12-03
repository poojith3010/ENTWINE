"""Tests for CAFA separability ratio, fairness metrics, and injected-fault benchmark."""

from __future__ import annotations

import numpy as np
import pandas as pd
from sqlalchemy import text

from models.cafa_detector import fit_cafa
from models.cafa_fairness_audit import (
    BENCHMARK_DISCLAIMER,
    compute_fairness_metrics,
    compute_separability_ratio,
    evaluate_injected_fault_slice,
    inject_faults_into_holdout,
)
from models.twin_data_connector import get_database_engine


def test_separability_ratio_and_fairness_gate_synthetic() -> None:
    residuals = np.array([1.0, -1.0, 0.5, -0.5, 10.0, -8.0, 12.0, -10.0])
    y_true = np.array([0, 0, 0, 0, 1, 1, 1, 1])
    y_pred = np.array([0, 0, 1, 0, 1, 1, 1, 0])
    groups = np.array(["night", "night", "day", "day", "power_zscore", "power_zscore", "freq_dev", "freq_dev"])

    sep = compute_separability_ratio(residuals, y_true == 1)
    assert sep is not None and sep > 5.0

    summary = compute_fairness_metrics(y_true, y_pred, groups, residuals=residuals)
    assert summary.applicable is True
    assert abs((summary.recall_disparity or 0.0) - 0.5) < 1e-6
    assert summary.chi2 is not None and summary.chi2_p_value is not None

    flat_res = np.array([5.0, -5.0, 5.0, -5.0, 0.5, -0.5, 0.5, -0.5])
    sep_low = compute_separability_ratio(flat_res, y_true == 1)
    assert sep_low is not None and sep_low < 1.0
    summary_low = compute_fairness_metrics(y_true, y_pred, residuals=flat_res)
    assert summary_low.applicable is False


def test_injected_fault_isolation_and_no_mask_leakage() -> None:
    idx = pd.date_range("2025-05-01", periods=220, freq="15min", tz="UTC")
    rng = np.random.default_rng(7)
    base = pd.DataFrame(
        {
            "real_power_kw": 25.0 + rng.normal(0, 0.4, size=len(idx)),
            "real_power_a_kw": 8.0 + rng.normal(0, 0.1, size=len(idx)),
            "real_power_b_kw": 8.5 + rng.normal(0, 0.1, size=len(idx)),
            "real_power_c_kw": 8.5 + rng.normal(0, 0.1, size=len(idx)),
            "current_avg_a": 40.0 + rng.normal(0, 0.5, size=len(idx)),
            "current_a_a": 40.0 + rng.normal(0, 0.5, size=len(idx)),
            "current_b_a": 40.0 + rng.normal(0, 0.5, size=len(idx)),
            "current_c_a": 40.0 + rng.normal(0, 0.5, size=len(idx)),
            "voltage_ll_avg_v": 415.0 + rng.normal(0, 1.0, size=len(idx)),
            "voltage_ln_avg_v": 240.0 + rng.normal(0, 0.5, size=len(idx)),
            "frequency_hz": 50.0 + rng.normal(0, 0.02, size=len(idx)),
            "power_factor_pct": 94.0 + rng.normal(0, 0.4, size=len(idx)),
        },
        index=idx,
    )
    train_df = base.iloc[:150]
    holdout_df = base.iloc[150:].copy()
    snapshot_before = holdout_df.copy()

    inj_df, mask = inject_faults_into_holdout(
        holdout_df,
        fault_type="power_zscore",
        magnitude=2.5,
        seed=42,
        n_blocks=2,
        block_len=3,
    )
    assert int(mask.sum()) == 6
    assert "anomaly" not in inj_df.columns
    assert "anomaly_source" not in inj_df.columns
    pd.testing.assert_frame_equal(holdout_df, snapshot_before)
    pd.testing.assert_frame_equal(inj_df.loc[~mask], snapshot_before.loc[~mask])

    model = fit_cafa(train_df, version="test-bench")
    results = evaluate_injected_fault_slice(
        model,
        train_df,
        holdout_df,
        asset_code="SYNTH-TEST",
        fault_magnitudes={"power_zscore": (2.5,), "freq_deviation": (1.5,), "poor_pf": (0.55,)},
        n_blocks=2,
        block_len=3,
    )
    assert len(results) == 3
    assert all("recall_disparity" in r for r in results)


def test_real_audit_has_injected_benchmark_and_no_blocked_status() -> None:
    engine = get_database_engine()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT asset_code, stratum, rho, applicable, status, detail
                    FROM cafa_audit_results
                    """
                )
            ).all()
        assert len(rows) > 0
        statuses = {r[4] for r in rows}
        assert "blocked_missing_spec" not in statuses
        assert "injected_fault_benchmark" in statuses
        assert "stratified_summary_only" in statuses
        for asset_code, stratum, rho, applicable, status, detail in rows:
            if status == "injected_fault_benchmark":
                assert BENCHMARK_DISCLAIMER in (detail or "")
    finally:
        engine.dispose()
