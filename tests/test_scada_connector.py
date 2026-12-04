"""Tests for real telemetry connectors (CSV drop, HTTP poll, Modbus-TCP) and monitoring."""

from __future__ import annotations

import json
import struct
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.twin_v2 import router as twin_v2_router
from twin.adapters.scada import (
    CsvDropConnector,
    HttpPollerConnector,
    ModbusRegisterSpec,
    ModbusTcpConnector,
    decode_modbus_registers,
    map_external_metrics,
)
from twin.monitoring import compute_operational_monitoring


def test_csv_drop_connector_parses_ist_dedups_and_archives(tmp_path: Path) -> None:
    drop = tmp_path / "drop"
    drop.mkdir()
    csv_file = drop / "meter_export.csv"
    csv_file.write_text(
        "timestamp,asset_code,Real Power (kW),Power Factor (%),ignored_col\n"
        "2026-12-04 12:00:00,PH-01-A,22.5,93.2,foo\n"
        "2026-12-04 12:00:00,FROM_POWERHOUSE_2,99.9,90.0,bar\n",
        encoding="utf-8",
    )

    ingestor = MagicMock()
    conn = CsvDropConnector(
        drop_dir=drop,
        default_tz="IST",
        field_map={"Real Power (kW)": "real_power_kw", "Power Factor (%)": "power_factor_pct"},
        ingestor=ingestor,
    )
    out = conn.poll_once()
    assert out["files_processed"] == 1
    assert out["ticks_ingested"] == 1
    assert out["errors"] == []

    # Verify IST 12:00 -> UTC 06:30 conversion and out-of-scope filtering
    ts_arg, readings_arg = ingestor.ingest_tick.call_args.args
    assert ts_arg == datetime(2026, 12, 4, 6, 30, tzinfo=timezone.utc)
    assert list(readings_arg.keys()) == ["PH-01-A"]
    assert readings_arg["PH-01-A"]["real_power_kw"] == 22.5
    assert (drop / "processed" / "meter_export.csv").is_file()

    # Re-dropping an identical file content must be SHA-256 deduplicated
    dup_file = drop / "meter_export_copy.csv"
    dup_file.write_text(
        "timestamp,asset_code,Real Power (kW),Power Factor (%),ignored_col\n"
        "2026-12-04 12:00:00,PH-01-A,22.5,93.2,foo\n"
        "2026-12-04 12:00:00,FROM_POWERHOUSE_2,99.9,90.0,bar\n",
        encoding="utf-8",
    )
    out2 = conn.poll_once()
    assert out2["files_processed"] == 0
    assert out2["ticks_ingested"] == 0


def test_http_poller_connector_maps_and_ingests(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {
                "timestamp": "2026-12-04T08:00:00Z",
                "readings": {
                    "PH-A-MAIN": {"kw": 18.4, "pf": 94.1},
                    "TBD": {"kw": 99.0},
                },
            }

    class _Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url, headers=None):
            return _Resp()

    monkeypatch.setattr("twin.adapters.scada.httpx.Client", _Client)
    ingestor = MagicMock()
    poller = HttpPollerConnector(
        url="http://scada.local/api/readings",
        field_map={"kw": "real_power_kw", "pf": "power_factor_pct"},
        ingestor=ingestor,
    )
    out = poller.poll_once()
    assert out["ticks_ingested"] == 1
    ts_arg, readings_arg = ingestor.ingest_tick.call_args.args
    assert ts_arg == datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)
    assert readings_arg == {"PH-01-A": {"real_power_kw": 18.4, "power_factor_pct": 94.1}}


def test_modbus_register_decoding_and_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = struct.pack(">f", 415.25)
    regs = list(struct.unpack(">HH", raw))
    val = decode_modbus_registers(regs, "float32_be", scale=1.0)
    assert val == pytest.approx(415.25, rel=1e-5)
    assert decode_modbus_registers([0xFFEC], "int16", scale=0.1) == pytest.approx(-2.0)

    monkeypatch.setattr(
        "twin.adapters.scada.read_modbus_tcp_registers",
        lambda host, port, unit_id, fc, addr, count, **kw: regs,
    )
    ingestor = MagicMock()
    modbus = ModbusTcpConnector(
        host="10.0.0.10",
        port=502,
        registers=[ModbusRegisterSpec(asset_code="PH-01-MAIN-VCB", metric="real_power_kw", address=100)],
        ingestor=ingestor,
    )
    out = modbus.poll_once()
    assert out["ticks_ingested"] == 1
    assert out["errors"] == []
    _, payload = ingestor.ingest_tick.call_args.args
    assert payload["PH-01-MAIN-VCB"]["real_power_kw"] == pytest.approx(415.25, rel=1e-5)


def test_map_external_metrics_filters_nan_and_unknown() -> None:
    mapped = map_external_metrics({"real_power_kw": "55.2", "frequency_hz": "nan", "bogus": 12})
    assert mapped == {"real_power_kw": 55.2, "frequency_hz": None}


def test_operational_monitoring_and_api_routes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "api.twin_v2.compute_operational_monitoring",
        lambda: {
            "overall_health": "healthy",
            "database_connected": True,
            "assets_total": 9,
            "assets_active": 8,
            "assets_stale": 0,
            "assets_source_ended": 1,
            "recent_checks_warn": 1,
            "recent_checks_fail": 0,
            "jobs_queued": 0,
            "jobs_done": 5,
            "jobs_failed": 0,
            "anomalies_new": 2,
            "anomalies_acknowledged": 1,
            "anomalies_resolved": 0,
            "per_asset_health": [],
            "alerts": [],
        },
    )
    app = FastAPI()
    app.include_router(twin_v2_router)
    with TestClient(app) as client:
        r_mon = client.get("/api/v2/twin/monitoring")
        assert r_mon.status_code == 200
        assert r_mon.json()["overall_health"] == "healthy"

        drop_dir = tmp_path / "drop"
        drop_dir.mkdir()
        r_poll = client.post(
            "/api/v2/twin/connector/poll-once",
            json={"connector_type": "csv_drop", "config": {"drop_dir": str(drop_dir)}},
        )
        assert r_poll.status_code == 200
        assert r_poll.json()["outcome"]["files_processed"] == 0


def test_operational_monitoring_handles_offline_db() -> None:
    report = compute_operational_monitoring("postgresql://entwine_admin:bad@127.0.0.1:59999/none")
    assert report["database_connected"] is False
    assert report["overall_health"] == "offline"
