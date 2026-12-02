"""Tests for Phase 3 CAFA fairness & separability audit scaffold."""

from __future__ import annotations

import numpy as np
from sqlalchemy import text

from models.cafa_fairness_audit import compute_fairness_metrics
from models.twin_data_connector import get_database_engine


def test_synthetic_fairness_disparity_and_rho_gate() -> None:
    y_true = np.array([1, 1, 1, 1, 0, 0, 1, 1, 1, 1, 0, 0])
    # Group A: 3/4 recall (0.75); Group B: 1/4 recall (0.25) -> disparity = 0.50
    y_pred = np.array([1, 1, 1, 0, 0, 1, 1, 0, 0, 0, 0, 0])
    groups = np.array(["Fault A"] * 6 + ["Fault B"] * 6)

    res_applicable = compute_fairness_metrics(y_true, y_pred, groups, rho=1.45)
    assert res_applicable.applicable is True
    assert abs(res_applicable.group_recalls["Fault A"] - 0.75) < 1e-6
    assert abs(res_applicable.group_recalls["Fault B"] - 0.25) < 1e-6
    assert abs((res_applicable.recall_disparity or 0.0) - 0.50) < 1e-6

    res_not_applicable = compute_fairness_metrics(y_true, y_pred, groups, rho=0.85)
    assert res_not_applicable.applicable is False


def test_real_audit_marks_missing_spec_without_fabricating_rho() -> None:
    engine = get_database_engine()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT asset_code, stratum, rho, applicable, status, n_samples
                    FROM cafa_audit_results
                    """
                )
            ).all()
        assert len(rows) >= 9
        for asset_code, stratum, rho, applicable, status, n_samples in rows:
            assert status == "blocked_missing_spec"
            assert rho is None
            assert applicable is None
            assert n_samples is not None
    finally:
        engine.dispose()
