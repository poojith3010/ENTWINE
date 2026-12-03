"""Integration tests for FastAPI v2 digital twin endpoints and SSE stream."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from api.main import app


@pytest.fixture(scope="module")
def v2_client() -> TestClient:
    with TestClient(app) as client:
        yield client


def test_v2_state_and_scope_404(v2_client: TestClient) -> None:
    r_all = v2_client.get("/api/v2/twin/state")
    assert r_all.status_code == 200
    items = r_all.json()
    assert len(items) == 9

    r_legacy = v2_client.get("/api/v2/twin/state/PH-A-MAIN")
    assert r_legacy.status_code == 200
    assert r_legacy.json()["asset_code"] == "PH-01-A"

    for bad in ("PH-01-MAIN", "TBD", "NONEXISTENT-999"):
        r_bad = v2_client.get(f"/api/v2/twin/state/{bad}")
        assert r_bad.status_code == 404


def test_v2_history_cursor_pagination(v2_client: TestClient) -> None:
    r1 = v2_client.get(
        "/api/v2/twin/history/PH-01-B",
        params={"start": "2025-01-25T00:00:00Z", "end": "2025-01-25T05:00:00Z", "limit": 5},
    )
    assert r1.status_code == 200
    p1 = r1.json()
    assert p1["asset_code"] == "PH-01-B"
    assert len(p1["items"]) == 5
    assert p1["next_cursor"] is not None

    r2 = v2_client.get(
        "/api/v2/twin/history/PH-01-B",
        params={
            "start": "2025-01-25T00:00:00Z",
            "end": "2025-01-25T05:00:00Z",
            "limit": 5,
            "cursor": p1["next_cursor"],
        },
    )
    assert r2.status_code == 200
    p2 = r2.json()
    assert len(p2["items"]) == 5
    assert p2["items"][0]["time"] > p1["items"][-1]["time"]


def test_v2_checks_and_energy_balance(v2_client: TestClient) -> None:
    r_chk = v2_client.get("/api/v2/twin/checks", params={"asset_code": "PH-01-A", "limit": 10})
    assert r_chk.status_code == 200
    assert isinstance(r_chk.json(), list)

    r_bal = v2_client.get("/api/v2/twin/energy-balance", params={"limit": 10})
    assert r_bal.status_code == 200
    rows = r_bal.json()
    assert len(rows) > 0
    hyps = {r["hypothesis"] for r in rows}
    assert "blocks_plus_ltg_excl_ups" in hyps
    assert "blocks_plus_ltg_incl_ups" in hyps


def test_v2_sync_start_stop_status_and_sse_stream(v2_client: TestClient) -> None:
    # Start a fast bounded replay in the background (non-blocking)
    t0 = time.monotonic()
    r_start = v2_client.post(
        "/api/v2/twin/sync/start",
        json={
            "start": "2025-12-31T18:00:00Z",
            "end": "2026-01-31T11:00:00Z",
            "speed": 50000.0,
        },
    )
    elapsed = time.monotonic() - t0
    assert r_start.status_code == 200
    assert elapsed < 2.0
    body = r_start.json()
    assert "sync_run_id" in body

    r_stat = v2_client.get("/api/v2/twin/sync/status")
    assert r_stat.status_code == 200
    assert "status" in r_stat.json()

    # Verify SSE emits twin_state event
    with v2_client.stream("GET", "/api/v2/twin/stream?poll_interval_sec=0.1&max_events=1") as resp:
        assert resp.status_code == 200
        text_body = "".join(resp.iter_text())
        assert "event: twin_state" in text_body

    r_stop = v2_client.post("/api/v2/twin/sync/stop")
    assert r_stop.status_code == 200

    # Ensure twin_state is restored to dataset end for R4 parity checks
    from twin.adapters.replay import ReplayAdapter
    from twin.sync.loop import run_sync
    from datetime import datetime, timezone

    run_sync(
        adapter=ReplayAdapter(),
        start=datetime(2025, 12, 31, 18, 0, tzinfo=timezone.utc),
        end=None,
        speed_factor=0.0,
    )


def test_v2_phase3_models_audit_anomalies_and_explain_jobs(v2_client: TestClient) -> None:
    r_models = v2_client.get("/api/v2/twin/models")
    assert r_models.status_code == 200
    models = r_models.json()
    assert len(models) >= 17
    assert any(m["model_kind"] == "cafa" for m in models)
    assert any(m["model_kind"] == "grcf" for m in models)

    r_audit = v2_client.get("/api/v2/twin/audit/cafa")
    assert r_audit.status_code == 200
    audit_rows = r_audit.json()
    assert len(audit_rows) >= 9
    statuses = {r["status"] for r in audit_rows}
    assert "blocked_missing_spec" not in statuses
    assert "injected_fault_benchmark" in statuses

    r_anom = v2_client.get("/api/v2/twin/anomalies", params={"limit": 50})
    assert r_anom.status_code == 200
    anomalies = r_anom.json()
    assert len(anomalies) > 0

    target = next(
        (a for a in anomalies if a.get("asset_code") != "PH-01-DG1"),
        anomalies[0],
    )
    aid = target["anomaly_id"]

    r_detail = v2_client.get(f"/api/v2/twin/anomalies/{aid}")
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["anomaly_id"] == aid
    assert detail["observed_window"] is not None

    r_explain = v2_client.post(f"/api/v2/twin/anomalies/{aid}/explain")
    assert r_explain.status_code == 202
    job_payload = r_explain.json()
    assert job_payload["anomaly_id"] == aid
    assert "job_id" in job_payload

    r_job = v2_client.get(f"/api/v2/twin/jobs/{job_payload['job_id']}")
    assert r_job.status_code == 200
    assert r_job.json()["kind"] == "grcf_explain"


def test_v2_phase5_topology_and_anomalies_status_filter(v2_client: TestClient) -> None:
    r_topo = v2_client.get("/api/v2/twin/topology")
    assert r_topo.status_code == 200
    topo = r_topo.json()
    assert len(topo["nodes"]) == 9
    assert len(topo["edges"]) == 7
    assert all("confirmed" in e for e in topo["edges"])
    assert all(e["confirmed"] is False for e in topo["edges"])
    assert {n["asset_code"] for n in topo["nodes"]} >= {
        "PH-01-MAIN-VCB", "PH-01-A", "PH-01-B", "PH-01-B-UPS",
        "PH-01-C", "PH-01-D", "PH-01-E", "PH-01-LTG", "PH-01-DG1",
    }

    r_status = v2_client.get("/api/v2/twin/anomalies", params={"status": "new", "limit": 5})
    assert r_status.status_code == 200
    assert all(row["status"] == "new" for row in r_status.json())


def test_v2_monthly_history_is_aggregated_from_twin_state(v2_client: TestClient) -> None:
    response = v2_client.get(
        "/api/v2/twin/monthly/PH-01-A",
        params={"months": 24},
    )

    assert response.status_code == 200
    rows = response.json()
    assert rows
    assert all(
        {"month", "average_real_power_kw", "average_power_factor_pct"} <= row.keys()
        for row in rows
    )
    assert [row["month"] for row in rows] == sorted(row["month"] for row in rows)


def test_v2_forecast_returns_future_values_and_backtest_metrics(v2_client: TestClient) -> None:
    response = v2_client.get("/api/v2/twin/forecast/PH-01-MAIN-VCB")

    assert response.status_code == 200
    body = response.json()
    assert body["asset_code"] == "PH-01-MAIN-VCB"
    assert body["model_name"] == "weekly_seasonal_median"
    assert body["interval_minutes"] == 15
    assert len(body["forecast"]) == 96
    assert body["forecast"][0]["time"] > body["source_as_of"]
    assert body["validation"]["points"] > 0
    assert "stale_input" in body


def test_v2_forecast_accepts_a_specific_local_calendar_date(v2_client: TestClient) -> None:
    state_response = v2_client.get("/api/v2/twin/state/PH-01-MAIN-VCB")
    assert state_response.status_code == 200
    latest = datetime.fromisoformat(
        state_response.json()["as_of_time"].replace("Z", "+00:00")
    ).astimezone(ZoneInfo("Asia/Kolkata"))
    requested_date = latest.date() + timedelta(days=14)

    response = v2_client.get(
        "/api/v2/twin/forecast/PH-01-MAIN-VCB",
        params={
            "target_date": requested_date.isoformat(),
            "timezone": "Asia/Kolkata",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["target_date"] == requested_date.isoformat()
    assert body["timezone"] == "Asia/Kolkata"
    assert len(body["forecast"]) == 96
    assert body["daily_energy_kwh"] > 0
    assert "daily_energy_mae_kwh" in body["validation"]
