"""Phase 0 verification tests: IST->UTC parity for Block A and historical API anchoring."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from ingestion.config import DATA_DIR
from ingestion.ingest_a_block import _parse_ist_timestamp_to_utc, parse_excel

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=_ENV_PATH, override=False)


def _sync_engine() -> Engine:
    db_user = os.getenv("DB_USER", "entwine_admin")
    db_password = os.getenv("DB_PASSWORD", "change_me_now")
    db_host = os.getenv("DB_HOST", "localhost")
    db_port = os.getenv("DB_PORT", "5432")
    db_name = os.getenv("DB_NAME", "entwine_twin")
    return create_engine(
        f"postgresql+psycopg2://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}",
        pool_pre_ping=True,
    )


def test_parse_ist_timestamp_to_utc_matches_normalize() -> None:
    """IST wall-clock strings and naive datetimes convert to UTC (-05:30)."""
    ts_str = _parse_ist_timestamp_to_utc("1/1/2025 12:15:00 AM")
    assert ts_str == pd.Timestamp("2024-12-31 18:45:00+00:00")

    ts_naive = _parse_ist_timestamp_to_utc(datetime(2025, 1, 1, 0, 15, 0))
    assert ts_naive == pd.Timestamp("2024-12-31 18:45:00+00:00")

    ts_uuid = _parse_ist_timestamp_to_utc("ID: 051d6a59-3b7c-42db-9791-57b51280a984")
    assert pd.isna(ts_uuid)


def test_parse_excel_ist_to_utc_on_mock_xls(tmp_path: Path) -> None:
    """parse_excel converts IST Timestamp strings to UTC timestamps."""
    dummy = tmp_path / "dummy.xls"
    dummy.write_bytes(b"placeholder")

    raw_header_df = pd.DataFrame([["Title"], ["Timestamp", "Real Power (kW)"]])
    data_df = pd.DataFrame(
        {
            "Timestamp": [
                "1/1/2025 12:15:00 AM",
                "1/1/2025 12:30:00 AM",
                "ID: 051d6a59-3b7c-42db-9791-57b51280a984",
            ],
            "POWERHOUSE_1.A_BLOCK\nReal Power (kW)": [4.712, 4.479, None],
        }
    )

    with patch("ingestion.ingest_a_block.pd.read_excel", side_effect=[raw_header_df, data_df]):
        melted = parse_excel(dummy)

    assert len(melted) == 2
    times = sorted(melted["time"].tolist())
    assert times[0] == pd.Timestamp("2024-12-31 18:45:00+00:00")
    assert times[1] == pd.Timestamp("2024-12-31 19:00:00+00:00")


def test_state_telemetry_timestamps_equal_interval_telemetry() -> None:
    """Block A state_telemetry timestamps match interval_telemetry for the XLS readings."""
    source_file = (
        DATA_DIR
        / "POWERHOUSE_1"
        / "POWERHOUSE_1.A_BLOCK"
        / "New Tabular Report for report(2).xls"
    )
    if not source_file.exists():
        pytest.skip("Block A source workbook is required to verify imported timestamp parity.")

    engine = _sync_engine()
    try:
        with engine.connect() as conn:
            st_rows = conn.execute(
                text(
                    """
                    SELECT DISTINCT st.time
                    FROM state_telemetry st
                    JOIN meters m ON m.meter_id = st.meter_id
                    WHERE m.meter_code = 'PH-A-MAIN'
                    ORDER BY st.time ASC
                    """
                )
            ).fetchall()
            it_rows = conn.execute(
                text(
                    """
                    SELECT DISTINCT it.ts
                    FROM interval_telemetry it
                    JOIN source_files sf ON sf.source_file_id = it.source_file_id
                    WHERE it.source_name = 'POWERHOUSE_1.A_BLOCK'
                      AND sf.file_name = 'New Tabular Report for report(2).xls'
                    ORDER BY it.ts ASC
                    """
                )
            ).fetchall()

            st_times = [r[0] for r in st_rows]
            it_times = [r[0] for r in it_rows]
            assert len(st_times) == 33528
            assert st_times == it_times

            # Spot-check reading values at the first timestamp
            pair = conn.execute(
                text(
                    """
                    SELECT st.reading_value, it.real_power_kw
                    FROM state_telemetry st
                    JOIN meters m ON m.meter_id = st.meter_id
                    JOIN interval_telemetry it
                      ON it.ts = st.time
                     AND it.source_name = 'POWERHOUSE_1.A_BLOCK'
                    WHERE m.meter_code = 'PH-A-MAIN'
                      AND st.parameter_name = 'Real Power (kW)'
                      AND st.time = :ts
                    """
                ),
                {"ts": st_times[0]},
            ).fetchone()
            assert pair is not None
            assert abs(float(pair[0]) - float(pair[1])) < 1e-3
    finally:
        engine.dispose()


def test_v1_historical_window_and_monthly_endpoints() -> None:
    """/window and /monthly anchor to MAX(time) and support explicit start/end."""
    from api.main import app

    engine = _sync_engine()
    try:
        with engine.connect() as conn:
            latest = conn.execute(
                text(
                    """
                    SELECT MAX(st.time)
                    FROM state_telemetry st
                    JOIN meters m ON m.meter_id = st.meter_id
                    WHERE m.meter_code = 'PH-A-MAIN'
                    """
                )
            ).scalar_one()
            expected_explicit_count = conn.execute(
                text(
                    """
                    SELECT COUNT(DISTINCT st.time)
                    FROM state_telemetry st
                    JOIN meters m ON m.meter_id = st.meter_id
                    WHERE m.meter_code = 'PH-A-MAIN'
                      AND st.time BETWEEN '2025-01-01T00:00:00Z' AND '2025-01-01T06:00:00Z'
                    """
                )
            ).scalar_one()
    finally:
        engine.dispose()
    assert latest is not None

    with TestClient(app) as client:
        resp_w = client.get("/api/v1/telemetry/PH-A-MAIN/window?hours=48")
        assert resp_w.status_code == 200
        pts = resp_w.json()
        assert len(pts) > 0
        latest_response_time = datetime.fromisoformat(pts[-1]["time"].replace("Z", "+00:00"))
        assert latest_response_time == latest

        resp_w_explicit = client.get(
            "/api/v1/telemetry/PH-A-MAIN/window",
            params={
                "start": "2025-01-01T00:00:00Z",
                "end": "2025-01-01T06:00:00Z",
            },
        )
        assert resp_w_explicit.status_code == 200
        pts_exp = resp_w_explicit.json()
        assert pts_exp
        assert len(pts_exp) == expected_explicit_count
        assert pts_exp[0]["time"] >= "2025-01-01T00:00:00Z"
        assert pts_exp[-1]["time"] <= "2025-01-01T06:00:00Z"

        resp_m = client.get("/api/v1/telemetry/PH-A-MAIN/monthly?months=24")
        assert resp_m.status_code == 200
        months = resp_m.json()
        assert len(months) >= 12
        assert months[-1]["month"].startswith(latest.strftime("%Y-%m-01"))

        resp_a = client.get("/api/v1/telemetry/PH-A-MAIN/anomaly-window")
        assert resp_a.status_code == 200
        assert len(resp_a.json()) > 0
