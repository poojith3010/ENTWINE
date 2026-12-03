"""Tests for the historical digital-twin real-power forecaster."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from twin.forecast import forecast_real_power, forecast_target_date


def _weekly_history(days: int = 56) -> list[dict[str, object]]:
    timestamps = pd.date_range(
        "2025-01-01T00:00:00Z",
        periods=days * 96,
        freq="15min",
    )
    readings = [
        {
            "time": timestamp.isoformat(),
            "real_power_kw": (
                300.0
                + timestamp.dayofweek * 10
                + timestamp.hour * 0.5
                + timestamp.minute / 15 * 0.05
            ),
        }
        for timestamp in timestamps
    ]
    return readings


def test_forecast_uses_weekly_seasonality_and_returns_validation_band() -> None:
    history = _weekly_history()
    latest = pd.Timestamp(history[-1]["time"])
    now = latest.to_pydatetime() + timedelta(hours=1)

    result = forecast_real_power(history, now=now)

    assert result["model_name"] == "weekly_seasonal_median"
    assert result["horizon_hours"] == 24
    assert result["interval_minutes"] == 15
    assert len(result["forecast"]) == 96
    first = result["forecast"][0]
    forecast_time = pd.Timestamp(first["time"])
    assert forecast_time == latest + pd.Timedelta(minutes=15)
    expected = (
        300.0
        + forecast_time.dayofweek * 10
        + forecast_time.hour * 0.5
        + forecast_time.minute / 15 * 0.05
    )
    assert first["predicted_real_power_kw"] == pytest.approx(expected)
    assert first["lower_80_kw"] <= first["predicted_real_power_kw"]
    assert first["upper_80_kw"] >= first["predicted_real_power_kw"]
    assert result["validation"]["points"] > 0
    assert result["validation"]["improvement_pct"] > 90
    assert result["stale_input"] is False


def test_forecast_flags_old_input_and_does_not_clamp_negative_power() -> None:
    history = _weekly_history()
    for row in history:
        row["real_power_kw"] = -10.0
    latest = pd.Timestamp(history[-1]["time"])

    result = forecast_real_power(
        history,
        horizon_hours=1,
        now=latest.to_pydatetime() + timedelta(days=30),
    )

    assert result["stale_input"] is True
    assert result["forecast"][0]["predicted_real_power_kw"] == -10.0


def test_forecast_rejects_insufficient_or_invalid_history() -> None:
    short_history = _weekly_history(days=7)

    with pytest.raises(ValueError, match="At least 14 days"):
        forecast_real_power(short_history)
    with pytest.raises(ValueError, match="between 1 and 168"):
        forecast_real_power(_weekly_history(), horizon_hours=0)


def test_forecast_handles_missing_readings_with_a_finite_fallback() -> None:
    history = _weekly_history()
    history = [
        row for index, row in enumerate(history)
        if index % 20 != 0
    ]

    result = forecast_real_power(history, horizon_hours=1)

    assert len(result["forecast"]) == 4
    assert all(
        np.isfinite(point["predicted_real_power_kw"])
        for point in result["forecast"]
    )


def _yearly_history() -> list[dict[str, object]]:
    timestamps = pd.date_range(
        "2024-01-01T00:00:00Z",
        "2025-12-31T23:45:00Z",
        freq="15min",
    )
    readings = []
    for timestamp in timestamps:
        seasonal = 35.0 * np.sin(2 * np.pi * timestamp.dayofyear / 365.25)
        daily = 25.0 * np.sin(2 * np.pi * (timestamp.hour * 4 + timestamp.minute / 15) / 96)
        weekly = 12.0 if timestamp.dayofweek < 5 else -8.0
        readings.append(
            {
                "time": timestamp.isoformat(),
                "real_power_kw": 400.0 + seasonal + daily + weekly,
            }
        )
    return readings


def test_target_date_forecast_uses_full_history_and_returns_daily_energy() -> None:
    history = _yearly_history()

    result = forecast_target_date(
        history,
        target_date=date(2026, 3, 10),
        timezone_name="Asia/Kolkata",
        now=pd.Timestamp("2025-12-31T23:45:00Z").to_pydatetime(),
    )

    assert result["model_name"] == "full_history_calendar_analog"
    assert result["target_date"] == "2026-03-10"
    assert result["timezone"] == "Asia/Kolkata"
    assert result["lead_days"] > 30
    assert result["training_points"] == len(history)
    assert len(result["forecast"]) == 96
    assert all(
        point["local_time"].startswith("2026-03-10")
        for point in result["forecast"]
    )
    assert result["forecast"][0]["time"] < result["forecast"][-1]["time"]
    expected_energy = sum(
        point["predicted_real_power_kw"] for point in result["forecast"]
    ) * 0.25
    assert result["daily_energy_kwh"] == pytest.approx(expected_energy, abs=0.01)
    assert result["validation"]["status"] == "validated"
    assert result["validation"]["backtest_days"] >= 5
    assert result["validation"]["improvement_pct"] > 0


def test_target_date_forecast_rejects_dates_outside_supported_range() -> None:
    history = _yearly_history()

    with pytest.raises(ValueError, match="within 365 days"):
        forecast_target_date(history, target_date=date(2027, 1, 2))
    with pytest.raises(ValueError, match="must be after"):
        forecast_target_date(history, target_date=date(2025, 12, 31))
    with pytest.raises(ValueError, match="Unknown timezone"):
        forecast_target_date(
            history,
            target_date=date(2026, 3, 10),
            timezone_name="Invalid/Timezone",
        )


def test_year_ahead_forecast_is_not_claimed_as_validated_without_year_ahead_holdouts() -> None:
    result = forecast_target_date(
        _yearly_history(),
        target_date=date(2026, 12, 31),
        timezone_name="Asia/Kolkata",
    )

    assert result["lead_days"] <= 365
    assert result["validation"]["status"] == "limited validation sample"
    assert 0 < result["validation"]["backtest_days"] < 5
    assert result["daily_energy_kwh"] > 0
