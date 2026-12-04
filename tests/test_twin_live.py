"""Tests for live digital twin adapter, incremental ingestion, v2 live API, and UI."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import gradio as gr
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.twin_v2 import get_db, router as twin_v2_router
from dashboard.app import build_dashboard, build_twin_operations_header
from dashboard.twin_view import process_grcf_jobs_ui, start_live_twin_ui, stop_live_twin_ui, triage_anomaly_ui
from registry.resolve import IN_SCOPE_SOURCES
from twin.adapters.base import SourceAdapter, SourceDescriptor
from twin.adapters.live import LiveBufferAdapter, normalize_metric_payload
from twin.live import LiveIngestResult, LiveTwinIngestor, build_realistic_live_tick


def _nine_descriptors() -> list[SourceDescriptor]:
    return [
        SourceDescriptor(
            measurement_source_id=idx + 1,
            source_name=sname,
            entwine_asset_code=code,
            asset_kind=kind,
        )
        for idx, (sname, code, kind) in enumerate(IN_SCOPE_SOURCES)
    ]


def test_live_buffer_adapter_satisfies_protocol_and_scope() -> None:
    adapter = LiveBufferAdapter(descriptors=_nine_descriptors())
    assert isinstance(adapter, SourceAdapter)
    assert adapter.mode == "live"
    assert len(adapter.sources()) == 9

    t1 = datetime(2026, 12, 3, 10, 15, tzinfo=timezone.utc)
    t0 = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)

    adapter.push_reading(t1, {"PH-A-MAIN": {"real_power_kw": 25.5, "power_factor_pct": 92.0}})
    adapter.push_reading(t0, {"PH-01-MAIN-VCB": {"real_power_kw": 450.0}})

    ticks = list(adapter.ticks())
    assert [t.time for t in ticks] == [t0, t1]
    assert ticks[1].rows[1]["real_power_kw"] == Decimal("25.5")
    assert adapter.last_timestamp(1) == t1

    with pytest.raises(ValueError, match="out of scope"):
        adapter.push_reading(t1, {"FROM_POWERHOUSE_2": {"real_power_kw": 10.0}})


def test_normalize_metric_payload_handles_invalid_and_none() -> None:
    norm = normalize_metric_payload({"real_power_kw": "123.45", "frequency_hz": float("nan"), "power_factor_pct": None})
    assert norm["real_power_kw"] == Decimal("123.45")
    assert norm["frequency_hz"] is None
    assert norm["power_factor_pct"] is None
    assert len(norm) == 17


def test_build_realistic_live_tick_physics_and_optional_fault() -> None:
    ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    baselines = {"PH-01-MAIN-VCB": 400.0, "PH-01-A": 20.0, "PH-01-B-UPS": 6.0}
    normal = build_realistic_live_tick(ts, baselines, np.random.default_rng(1))
    faulty = build_realistic_live_tick(
        ts, baselines, np.random.default_rng(1), anomaly_asset="PH-01-A", anomaly_multiplier=2.2
    )
    assert set(normal.keys()) == set(baselines.keys())
    assert "apparent_power_kva" in normal["PH-01-B-UPS"]
    assert "apparent_power_kva" not in normal["PH-01-A"]
    assert faulty["PH-01-A"]["real_power_kw"] > normal["PH-01-A"]["real_power_kw"] * 1.9
    assert faulty["PH-01-A"]["power_factor_pct"] < normal["PH-01-A"]["power_factor_pct"]


def test_live_twin_ingestor_updates_state_in_live_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    descs = _nine_descriptors()
    fake_conn = MagicMock()
    written_state: list[dict] = []
    written_history: list[dict] = []
    written_balance: list[tuple] = []

    monkeypatch.setattr("twin.live.psycopg2.connect", lambda *args, **kwargs: fake_conn)
    monkeypatch.setattr("twin.live._load_baselines", lambda conn, sids: ({(1, 0): 20.0}, {1: (datetime(2025, 1, 1).date(), datetime(2025, 10, 1).date())}))
    monkeypatch.setattr("twin.live._load_prior_context", lambda conn, sources, before_ts=None: ({}, {}, {}))
    monkeypatch.setattr("twin.live.create_sync_run", lambda **kwargs: None)
    monkeypatch.setattr("twin.live.update_sync_run_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr("twin.live.write_history_batch", lambda conn, rows: written_history.extend(rows) or len(rows))
    monkeypatch.setattr("twin.live.write_checks_batch", lambda conn, rows: None)
    monkeypatch.setattr("twin.live.write_balance_batch", lambda conn, rows: written_balance.extend(rows))
    monkeypatch.setattr("twin.live.upsert_twin_state", lambda conn, rows: written_state.clear() or written_state.extend(dict(r) for r in rows))

    ingestor = LiveTwinIngestor(dsn="postgresql://unused", enable_scoring=False)
    monkeypatch.setattr(ingestor._adapter, "sources", lambda: descs)

    ts = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    res = ingestor.ingest_tick(
        ts,
        {
            "PH-01-MAIN-VCB": {"real_power_kw": 420.0, "power_factor_pct": 94.0},
            "PH-01-A": {"real_power_kw": 25.0, "power_factor_pct": 92.0},
        },
        auto_queue_grcf=False,
    )

    assert res.timestamp == ts
    assert res.assets_updated == ["PH-01-A", "PH-01-MAIN-VCB"]
    assert res.balance_rows == 2
    assert len(written_history) == 2
    assert len(written_state) == 9
    assert all(row["source_mode"] == "live" for row in written_state)
    ph_a_state = next(r for r in written_state if r["measurement_source_id"] == 1)
    assert ph_a_state["source_status"] == "active"
    assert ph_a_state["staleness_sec"] == 0.0


def _v2_test_client(fake_session=None) -> TestClient:
    app = FastAPI()
    app.include_router(twin_v2_router)
    if fake_session is not None:
        async def _override():
            yield fake_session
        app.dependency_overrides[get_db] = _override
    return TestClient(app)


def test_v2_readiness_and_ingest_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "api.twin_v2.check_twin_readiness",
        lambda: {
            "status": "ready",
            "database_connected": True,
            "migrations_applied": ["001.sql", "002.sql", "003.sql", "004.sql", "005.sql"],
            "in_scope_sources": 9,
            "twin_state_rows": 9,
            "source_mode": "live",
            "cafa_models_active": 9,
            "grcf_models_active": 8,
            "baseline_params": 1000,
            "history_rows": 281987,
            "queued_grcf_jobs": 0,
            "done_grcf_jobs": 10,
            "open_anomalies": 2,
            "latest_as_of_time": "2026-12-03T12:00:00+00:00",
            "blockers": [],
        },
    )

    fake_ingestor = MagicMock()
    fake_ingestor.sync_run_id = "00000000-0000-0000-0000-000000000001"
    fake_ingestor.ingest_tick.return_value = LiveIngestResult(
        sync_run_id="00000000-0000-0000-0000-000000000001",
        timestamp=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
        assets_updated=["PH-01-A"],
        checks_flagged=0,
        balance_rows=2,
        episodes_upserted=0,
        grcf_jobs_queued=0,
        residuals_kw={"PH-01-A": 2.5},
    )
    monkeypatch.setattr("api.twin_v2._LIVE_INGESTOR", fake_ingestor)

    with _v2_test_client() as client:
        r_ready = client.get("/api/v2/twin/readiness")
        assert r_ready.status_code == 200
        assert r_ready.json()["status"] == "ready"
        assert r_ready.json()["source_mode"] == "live"

        r_bad = client.post(
            "/api/v2/twin/ingest",
            json={"readings": {"FROM_POWERHOUSE_2": {"real_power_kw": 50.0}}},
        )
        assert r_bad.status_code == 422

        r_ok = client.post(
            "/api/v2/twin/ingest",
            json={
                "timestamp": "2026-12-03T12:00:00Z",
                "readings": {"PH-01-A": {"real_power_kw": 22.5, "power_factor_pct": 93.0}},
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["source_mode"] == "live"
        assert body["assets_updated"] == ["PH-01-A"]
        assert body["residuals_kw"]["PH-01-A"] == 2.5


def test_v2_jobs_process_and_triage_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "api.twin_v2.process_jobs",
        lambda once=True, max_jobs=5: [{"job_id": "j1", "status": "done"}],
    )

    class _FakeRow:
        def mappings(self):
            return self

        def first(self):
            return {"anomaly_id": 42, "asset_code": "PH-01-A", "status": "acknowledged", "severity": "high", "explanation_status": "done"}

    class _FakeAsyncSession:
        async def execute(self, stmt, params):
            return _FakeRow()

        async def commit(self):
            return None

        async def rollback(self):
            return None

    with _v2_test_client(_FakeAsyncSession()) as client:
        r_jobs = client.post("/api/v2/twin/jobs/process?max_jobs=3")
        assert r_jobs.status_code == 200
        assert r_jobs.json()["done"] == 1

        r_bad_status = client.patch("/api/v2/twin/anomalies/42/status", json={"status": "invalid"})
        assert r_bad_status.status_code == 422

        r_ack = client.patch("/api/v2/twin/anomalies/42/status", json={"status": "acknowledged"})
        assert r_ack.status_code == 200
        assert r_ack.json()["status"] == "acknowledged"


def test_dashboard_exposes_live_twin_controls_and_dynamic_header(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        def __init__(self, status_code: int, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self._payload

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url, **_kwargs):
            if url.endswith("/api/v2/twin/readiness"):
                return _Resp(
                    200,
                    {
                        "status": "ready",
                        "source_mode": "live",
                        "live_feed_status": "running",
                        "twin_state_rows": 9,
                        "cafa_models_active": 9,
                        "grcf_models_active": 8,
                        "open_anomalies": 1,
                        "queued_grcf_jobs": 0,
                        "blockers": [],
                    },
                )
            return _Resp(
                200,
                [{"asset_code": "PH-01-MAIN-VCB", "real_power_kw": 412.5, "source_status": "active"}],
            )

    monkeypatch.setattr("dashboard.app.httpx.Client", lambda **_kwargs: _Client())
    pill, strip = build_twin_operations_header()
    assert "LIVE (STREAMING)" in pill
    assert "412.5 kW" in strip
    assert "9 / 8" in strip

    blocks = build_dashboard()
    assert isinstance(blocks, gr.Blocks)
    button_labels = {
        c["props"].get("value")
        for c in blocks.get_config_file()["components"]
        if c["type"] == "button"
    }
    assert "Start live twin" in button_labels
    assert "Stop live twin" in button_labels
    assert "Start Live Twin" in button_labels
    assert "Process Queued GrCF Jobs" in button_labels
    assert "Acknowledge" in button_labels
    assert "Resolve" in button_labels
