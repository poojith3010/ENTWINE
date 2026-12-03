"""Analytic and real-data tests for Phase 4 stateless PF correction what-if."""

from __future__ import annotations

import math

import pytest
from fastapi.testclient import TestClient

from api.main import app
from twin.scenarios.pf_correction import compute_pf_correction


def test_analytic_pf_correction_100kw_080_to_095() -> None:
    rows = [
        {"time": "2025-05-01T10:00:00Z", "real_power_kw": 100.0, "power_factor_pct": 80.0},
        {"time": "2025-05-01T10:15:00Z", "real_power_kw": 100.0, "power_factor_pct": None},
        {"time": "2025-05-01T10:30:00Z", "real_power_kw": 100.0, "power_factor_pct": -50.0},
    ]
    res = compute_pf_correction(rows, asset_code="PH-01-A", target_pf=0.95)
    assert res["advisory"] is True
    assert res["persisted"] is False
    assert res["summary"]["total_intervals"] == 3
    assert res["summary"]["included_intervals"] == 1
    assert res["summary"]["excluded_intervals"] == 2

    item = res["series"][0]
    assert math.isclose(item["apparent_power_before_kva"], 125.0, abs_tol=1e-3)
    assert math.isclose(item["apparent_power_after_kva"], 100.0 / 0.95, abs_tol=1e-3)
    expected_q = 100.0 * (math.tan(math.acos(0.80)) - math.tan(math.acos(0.95)))
    assert math.isclose(item["required_kvar"], expected_q, abs_tol=1e-2)
    assert res["excluded"][0]["reason"] == "null_metric"
    assert res["excluded"][1]["reason"] == "non_positive_or_leading_pf"


def test_pf_correction_validates_target_pf() -> None:
    with pytest.raises(ValueError):
        compute_pf_correction([], asset_code="PH-01-A", target_pf=1.2)
    with pytest.raises(ValueError):
        compute_pf_correction([], asset_code="PH-01-A", target_pf=0.0)


def test_pf_correction_endpoint_real_block() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/v2/twin/whatif/pf-correction",
            json={
                "asset_code": "PH-01-A",
                "start": "2025-05-01T00:00:00Z",
                "end": "2025-05-02T00:00:00Z",
                "target_pf": 0.95,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["advisory"] is True
        assert body["asset_code"] == "PH-01-A"
        assert body["summary"]["total_intervals"] > 0
        assert len(body["series"]) + len(body["excluded"]) == body["summary"]["total_intervals"]

        r_bad = client.post(
            "/api/v2/twin/whatif/pf-correction",
            json={
                "asset_code": "PH-01-MAIN",
                "start": "2025-05-01T00:00:00Z",
                "end": "2025-05-02T00:00:00Z",
                "target_pf": 0.95,
            },
        )
        assert r_bad.status_code == 404
