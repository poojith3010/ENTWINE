"""Database-independent tests for the full-history forecast API route."""

from __future__ import annotations

from datetime import timezone

import numpy as np
import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.sql.elements import TextClause

from api.twin_v2 import get_db, router


class _FakeResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def all(self) -> list[dict[str, object]]:
        return self._rows


class _FakeSession:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.statement: TextClause | None = None

    async def execute(self, statement: TextClause, params: dict[str, object]) -> _FakeResult:
        assert params["asset_code"] == "PH-01-MAIN-VCB"
        self.statement = statement
        return _FakeResult(self.rows)


def _history() -> list[dict[str, object]]:
    timestamps = pd.date_range(
        "2025-01-01T00:00:00Z",
        periods=60 * 96,
        freq="15min",
    )
    return [
        {
            "time": timestamp.to_pydatetime().astimezone(timezone.utc),
            "real_power_kw": float(
                300
                + timestamp.dayofweek * 10
                + timestamp.hour
                + 15 * np.sin(2 * np.pi * timestamp.dayofyear / 365.25)
            ),
        }
        for timestamp in timestamps
    ]


def _test_app(session: _FakeSession) -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    async def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    return app


def test_target_date_api_uses_full_history_and_returns_daily_consumption() -> None:
    session = _FakeSession(_history())

    with TestClient(_test_app(session)) as client:
        response = client.get(
            "/api/v2/twin/forecast/PH-01-MAIN-VCB",
            params={
                "target_date": "2025-03-15",
                "timezone": "Asia/Kolkata",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["target_date"] == "2025-03-15"
    assert body["timezone"] == "Asia/Kolkata"
    assert len(body["forecast"]) == 96
    assert body["daily_energy_kwh"] > 0
    assert body["validation"]["status"] == "validated"
    assert session.statement is not None
    assert "70 days" not in str(session.statement)


def test_target_date_api_rejects_dates_beyond_one_year() -> None:
    session = _FakeSession(_history())

    with TestClient(_test_app(session)) as client:
        response = client.get(
            "/api/v2/twin/forecast/PH-01-MAIN-VCB",
            params={
                "target_date": "2026-03-03",
                "timezone": "Asia/Kolkata",
            },
        )

    assert response.status_code == 422
    assert "within 365 days" in response.json()["detail"]
