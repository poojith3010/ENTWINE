"""Short-horizon real-power forecast from historical digital-twin readings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd

MODEL_NAME = "weekly_seasonal_median"
MIN_HISTORY_DAYS = 14
MAX_INTERVAL_MINUTES = 60
VALIDATION_DAYS = 28
STALE_AFTER_HOURS = 24.0
MAX_DATE_HORIZON_DAYS = 365
BACKTEST_TARGET_DAYS = 60


def _prepare_series(history: Sequence[Mapping[str, Any]]) -> tuple[pd.Series, datetime, int]:
    if not history:
        raise ValueError("No historical real-power readings are available.")

    frame = pd.DataFrame(history)
    if not {"time", "real_power_kw"}.issubset(frame.columns):
        raise ValueError("History rows must include time and real_power_kw.")

    frame["time"] = pd.to_datetime(frame["time"], utc=True, errors="coerce")
    frame["real_power_kw"] = pd.to_numeric(frame["real_power_kw"], errors="coerce")
    frame = frame.dropna(subset=["time", "real_power_kw"])
    if frame.empty:
        raise ValueError("History contains no valid real-power readings.")

    frame = frame.groupby("time", as_index=False)["real_power_kw"].median()
    frame = frame.sort_values("time")
    source_as_of = frame["time"].iloc[-1].to_pydatetime().astimezone(timezone.utc)

    deltas = frame["time"].diff().dt.total_seconds().dropna()
    positive_deltas = deltas[deltas > 0]
    if positive_deltas.empty:
        raise ValueError("At least two distinct reading timestamps are required.")
    interval_minutes = int(round(float(positive_deltas.median()) / 60.0))
    if interval_minutes < 1 or interval_minutes > MAX_INTERVAL_MINUTES:
        raise ValueError(
            f"Detected {interval_minutes}-minute cadence; supported cadence is 1-"
            f"{MAX_INTERVAL_MINUTES} minutes."
        )

    interval = pd.Timedelta(minutes=interval_minutes)
    series = (
        frame.set_index("time")["real_power_kw"]
        .resample(interval)
        .median()
        .astype(float)
    )
    observed = series.dropna()
    history_days = (observed.index[-1] - observed.index[0]).total_seconds() / 86400
    if history_days < MIN_HISTORY_DAYS:
        raise ValueError(
            f"At least {MIN_HISTORY_DAYS} days of history are required; "
            f"received {history_days:.1f} days."
        )
    return series, source_as_of, interval_minutes


def _predict_at(
    series: pd.Series,
    target_times: pd.DatetimeIndex,
    cutoff: pd.Timestamp,
) -> np.ndarray:
    """Use up to four prior weekly slots, then daily slots, then last observation."""
    training = series.loc[:cutoff].dropna()
    if training.empty:
        raise ValueError("No training readings exist before the forecast origin.")
    last_value = float(training.iloc[-1])
    predictions: list[float] = []

    for target_time in target_times:
        candidates: list[float] = []
        for weeks_ago in range(1, 5):
            previous_time = target_time - pd.Timedelta(days=7 * weeks_ago)
            if previous_time <= cutoff:
                previous_value = series.get(previous_time)
                if previous_value is not None and pd.notna(previous_value):
                    candidates.append(float(previous_value))

        if not candidates:
            for days_ago in range(1, 8):
                previous_time = target_time - pd.Timedelta(days=days_ago)
                if previous_time <= cutoff:
                    previous_value = series.get(previous_time)
                    if previous_value is not None and pd.notna(previous_value):
                        candidates.append(float(previous_value))

        predictions.append(float(np.median(candidates)) if candidates else last_value)

    return np.asarray(predictions, dtype=float)


def _rolling_validation(
    series: pd.Series,
    interval: pd.Timedelta,
    horizon_steps: int,
) -> tuple[dict[str, Any], np.ndarray]:
    observed = series.dropna()
    latest = observed.index[-1]
    first = observed.index[0]
    available_days = int((latest - first).total_seconds() // 86400)
    horizon_days = int(
        np.ceil(horizon_steps * interval.total_seconds() / 86400)
    )
    validation_days = min(
        VALIDATION_DAYS,
        max(0, available_days - 7 - horizon_days + 1),
    )
    if validation_days < 1:
        return (
            {
                "method": "rolling-origin versus last-value persistence",
                "days": 0,
                "points": 0,
                "mae_kw": None,
                "wape_pct": None,
                "baseline_mae_kw": None,
                "improvement_pct": None,
            },
            np.asarray([], dtype=float),
        )

    actual_values: list[float] = []
    predicted_values: list[float] = []
    baseline_values: list[float] = []
    residuals: list[float] = []
    for days_ago in range(
        validation_days + horizon_days - 1,
        horizon_days - 1,
        -1,
    ):
        origin = latest - pd.Timedelta(days=days_ago)
        target_times = pd.date_range(
            start=origin + interval,
            periods=horizon_steps,
            freq=interval,
        )
        predictions = _predict_at(series, target_times, origin)
        actual = series.reindex(target_times)
        training = series.loc[:origin].dropna()
        if training.empty:
            continue
        baseline = float(training.iloc[-1])

        for actual_value, predicted_value in zip(actual.to_numpy(), predictions):
            if not np.isfinite(actual_value):
                continue
            actual_float = float(actual_value)
            actual_values.append(actual_float)
            predicted_values.append(float(predicted_value))
            baseline_values.append(baseline)
            residuals.append(actual_float - float(predicted_value))

    if not actual_values:
        return (
            {
                "method": "rolling-origin versus last-value persistence",
                "days": validation_days,
                "points": 0,
                "mae_kw": None,
                "wape_pct": None,
                "baseline_mae_kw": None,
                "improvement_pct": None,
            },
            np.asarray([], dtype=float),
        )

    actual_array = np.asarray(actual_values, dtype=float)
    prediction_array = np.asarray(predicted_values, dtype=float)
    baseline_array = np.asarray(baseline_values, dtype=float)
    mae = float(np.mean(np.abs(actual_array - prediction_array)))
    baseline_mae = float(np.mean(np.abs(actual_array - baseline_array)))
    total_power = float(np.sum(np.abs(actual_array)))
    wape = (
        float(np.sum(np.abs(actual_array - prediction_array)) / total_power * 100)
        if total_power > 0
        else None
    )
    improvement = (
        float((baseline_mae - mae) / baseline_mae * 100)
        if baseline_mae > 0
        else None
    )
    return (
        {
            "method": "rolling-origin versus last-value persistence",
            "days": validation_days,
            "points": len(actual_values),
            "mae_kw": round(mae, 3),
            "wape_pct": round(wape, 3) if wape is not None else None,
            "baseline_mae_kw": round(baseline_mae, 3),
            "improvement_pct": round(improvement, 2) if improvement is not None else None,
        },
        np.asarray(residuals, dtype=float),
    )


def forecast_real_power(
    history: Sequence[Mapping[str, Any]],
    horizon_hours: int = 24,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Forecast real power from twin history without modifying twin state."""
    if not 1 <= horizon_hours <= 168:
        raise ValueError("horizon_hours must be between 1 and 168.")

    series, source_as_of, interval_minutes = _prepare_series(history)
    interval = pd.Timedelta(minutes=interval_minutes)
    horizon_steps = max(
        1,
        int(np.ceil(horizon_hours * 60 / interval_minutes)),
    )
    latest = series.dropna().index[-1]
    target_times = pd.date_range(
        start=latest + interval,
        periods=horizon_steps,
        freq=interval,
    )
    predictions = _predict_at(series, target_times, latest)
    validation, residuals = _rolling_validation(series, interval, horizon_steps)

    if residuals.size:
        lower_error, upper_error = np.quantile(residuals, [0.1, 0.9])
    else:
        lower_error = upper_error = None

    forecast_points: list[dict[str, Any]] = []
    for index, timestamp in enumerate(target_times):
        prediction = float(predictions[index])
        forecast_points.append(
            {
                "time": timestamp.to_pydatetime().astimezone(timezone.utc).isoformat(),
                "predicted_real_power_kw": round(prediction, 4),
                "lower_80_kw": (
                    round(prediction + float(lower_error), 4)
                    if lower_error is not None
                    else None
                ),
                "upper_80_kw": (
                    round(prediction + float(upper_error), 4)
                    if upper_error is not None
                    else None
                ),
            }
        )

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    age_hours = max(0.0, (current_time - source_as_of).total_seconds() / 3600)

    return {
        "model_name": MODEL_NAME,
        "horizon_hours": horizon_hours,
        "interval_minutes": interval_minutes,
        "source_as_of": source_as_of.isoformat(),
        "data_age_hours": round(age_hours, 2),
        "stale_input": age_hours > STALE_AFTER_HOURS,
        "training_points": int(series.notna().sum()),
        "forecast": forecast_points,
        "validation": validation,
    }


def _target_day_index(
    target_date: date,
    timezone_info: ZoneInfo,
    interval: pd.Timedelta,
) -> pd.DatetimeIndex:
    start = datetime.combine(target_date, time.min, tzinfo=timezone_info)
    end = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=timezone_info)
    return pd.date_range(start=start, end=end, freq=interval, inclusive="left")


def _seasonal_profile_prediction(
    local_series: pd.Series,
    target_times: pd.DatetimeIndex,
    cutoff: pd.Timestamp,
    lead_days: int,
    history_lookup: Mapping[pd.Timestamp, float],
) -> np.ndarray:
    """Blend full-history weekly and same-season analogs by forecast lead."""
    if lead_days <= 7:
        seasonal_weight = 0.2
    elif lead_days <= 30:
        seasonal_weight = 0.4
    elif lead_days <= 90:
        seasonal_weight = 0.6
    else:
        seasonal_weight = 0.8

    training = local_series.loc[:cutoff].dropna()
    if training.empty:
        raise ValueError("No training readings exist before the requested forecast date.")
    last_value = float(training.iloc[-1])
    max_weeks_ago = int((cutoff - local_series.index[0]).days // 7)
    predictions: list[float] = []
    for target_time in target_times:
        weekly_values: list[float] = []
        for weeks_ago in range(1, max_weeks_ago + 1):
            analog_date = target_time.date() - timedelta(days=7 * weeks_ago)
            analog_time = pd.Timestamp(
                datetime.combine(analog_date, target_time.timetz())
            )
            if analog_time <= cutoff:
                analog_value = history_lookup.get(analog_time)
                if analog_value is not None and pd.notna(analog_value):
                    weekly_values.append(float(analog_value))

        max_years_ago = target_time.year - local_series.index[0].year + 1
        seasonal_values: list[float] = []
        for years_ago in range(1, max_years_ago + 1):
            try:
                anniversary = target_time.date().replace(
                    year=target_time.year - years_ago
                )
            except ValueError:
                anniversary = target_time.date().replace(
                    year=target_time.year - years_ago,
                    day=28,
                )
            for day_offset in (-14, -7, 0, 7, 14):
                analog_date = anniversary + timedelta(days=day_offset)
                if analog_date.weekday() != target_time.weekday():
                    continue
                analog_time = pd.Timestamp(
                    datetime.combine(analog_date, target_time.timetz())
                )
                if analog_time <= cutoff:
                    analog_value = history_lookup.get(analog_time)
                    if analog_value is not None and pd.notna(analog_value):
                        seasonal_values.append(float(analog_value))

        weekly_prediction = float(np.median(weekly_values)) if weekly_values else last_value
        if seasonal_values:
            seasonal_prediction = float(np.median(seasonal_values))
            prediction = (
                (1.0 - seasonal_weight) * weekly_prediction
                + seasonal_weight * seasonal_prediction
            )
        else:
            prediction = weekly_prediction
        predictions.append(prediction)

    return np.asarray(predictions, dtype=float)


def _backtest_target_day(
    local_series: pd.Series,
    target_date: date,
    timezone_info: ZoneInfo,
    interval: pd.Timedelta,
    lead_days: int,
    source_clock: time,
    history_lookup: Mapping[pd.Timestamp, float],
) -> tuple[list[float], list[float], list[float], float | None]:
    target_times = _target_day_index(target_date, timezone_info, interval)
    required_history_days = max(
        MIN_HISTORY_DAYS,
        min(lead_days, MAX_DATE_HORIZON_DAYS),
    )
    cutoff_local = pd.Timestamp(
        datetime.combine(
            target_date - timedelta(days=lead_days),
            source_clock,
            tzinfo=timezone_info,
        )
    )
    if cutoff_local < local_series.dropna().index[0] + pd.Timedelta(
        days=required_history_days
    ):
        return [], [], [], None

    predicted = _seasonal_profile_prediction(
        local_series,
        target_times,
        cutoff_local,
        lead_days,
        history_lookup,
    )
    observed = local_series.reindex(target_times).to_numpy(dtype=float)
    valid = np.isfinite(observed)
    expected_points = len(target_times)
    if int(valid.sum()) < max(1, int(expected_points * 0.8)):
        return [], [], [], None

    actual_values = observed[valid].tolist()
    predicted_values = predicted[valid].tolist()
    training = local_series.loc[:cutoff_local].dropna()
    baseline_values = [float(training.iloc[-1])] * len(actual_values)
    slot_hours = interval.total_seconds() / 3600
    daily_error_kwh = float(
        (np.asarray(actual_values) - np.asarray(predicted_values)).sum() * slot_hours
    )
    return actual_values, predicted_values, baseline_values, daily_error_kwh


def _validate_target_date(
    local_series: pd.Series,
    target_date: date,
    timezone_info: ZoneInfo,
    interval: pd.Timedelta,
    lead_days: int,
    source_clock: time,
    history_lookup: Mapping[pd.Timestamp, float],
) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    data_start = local_series.dropna().index[0].date()
    latest_date = local_series.dropna().index[-1].date()
    required_history_days = max(
        MIN_HISTORY_DAYS,
        min(lead_days, MAX_DATE_HORIZON_DAYS),
    )
    earliest_target = max(
        data_start + timedelta(days=lead_days + required_history_days),
        latest_date - timedelta(days=BACKTEST_TARGET_DAYS - 1),
    )
    target_dates: list[date] = []
    current_date = earliest_target
    while current_date <= latest_date:
        if current_date != target_date:
            target_dates.append(current_date)
        current_date += timedelta(days=1)

    actual_values: list[float] = []
    predicted_values: list[float] = []
    baseline_values: list[float] = []
    daily_energy_errors: list[float] = []
    for validation_date in target_dates:
        actual, predicted, baseline, daily_error = _backtest_target_day(
            local_series,
            validation_date,
            timezone_info,
            interval,
            lead_days,
            source_clock,
            history_lookup,
        )
        actual_values.extend(actual)
        predicted_values.extend(predicted)
        baseline_values.extend(baseline)
        if daily_error is not None:
            daily_energy_errors.append(daily_error)

    if not actual_values:
        return (
            {
                "method": "rolling-origin calendar analog vs last-value baseline",
                "lead_days": lead_days,
                "backtest_days": 0,
                "points": 0,
                "mae_kw": None,
                "wape_pct": None,
                "baseline_mae_kw": None,
                "improvement_pct": None,
                "daily_energy_mae_kwh": None,
                "status": "insufficient matching-horizon history",
            },
            np.asarray([], dtype=float),
            np.asarray([], dtype=float),
        )

    actual_array = np.asarray(actual_values, dtype=float)
    prediction_array = np.asarray(predicted_values, dtype=float)
    baseline_array = np.asarray(baseline_values, dtype=float)
    mae = float(np.mean(np.abs(actual_array - prediction_array)))
    baseline_mae = float(np.mean(np.abs(actual_array - baseline_array)))
    total_power = float(np.sum(np.abs(actual_array)))
    wape = (
        float(np.sum(np.abs(actual_array - prediction_array)) / total_power * 100)
        if total_power > 0
        else None
    )
    improvement = (
        float((baseline_mae - mae) / baseline_mae * 100)
        if baseline_mae > 0
        else None
    )
    backtest_days = len(daily_energy_errors)
    return (
        {
            "method": "rolling-origin calendar analog vs last-value baseline",
            "lead_days": lead_days,
            "backtest_days": backtest_days,
            "points": len(actual_values),
            "mae_kw": round(mae, 3),
            "wape_pct": round(wape, 3) if wape is not None else None,
            "baseline_mae_kw": round(baseline_mae, 3),
            "improvement_pct": (
                round(improvement, 2) if improvement is not None else None
            ),
            "daily_energy_mae_kwh": round(
                float(np.mean(np.abs(daily_energy_errors))),
                3,
            ),
            "status": "validated" if backtest_days >= 5 else "limited validation sample",
        },
        actual_array - prediction_array,
        np.asarray(daily_energy_errors, dtype=float),
    )


def forecast_target_date(
    history: Sequence[Mapping[str, Any]],
    target_date: date,
    timezone_name: str = "Asia/Kolkata",
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Forecast real power and integrated energy for one future local calendar day."""
    try:
        timezone_info = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {timezone_name}") from exc

    series, source_as_of, interval_minutes = _prepare_series(history)
    interval = pd.Timedelta(minutes=interval_minutes)
    local_series = series.tz_convert(timezone_info).sort_index()
    history_lookup = local_series.to_dict()
    local_as_of = source_as_of.astimezone(timezone_info)
    lead_days = (target_date - local_as_of.date()).days
    if lead_days < 1:
        raise ValueError(
            "target_date must be after the latest source reading's local calendar date."
        )
    if lead_days > MAX_DATE_HORIZON_DAYS:
        raise ValueError(
            f"target_date must be within {MAX_DATE_HORIZON_DAYS} days of the latest "
            "source reading."
        )

    target_times = _target_day_index(target_date, timezone_info, interval)
    cutoff_local = pd.Timestamp(local_as_of)
    predictions = _seasonal_profile_prediction(
        local_series,
        target_times,
        cutoff_local,
        lead_days,
        history_lookup,
    )
    validation, residuals, daily_energy_errors = _validate_target_date(
        local_series,
        target_date,
        timezone_info,
        interval,
        lead_days,
        local_as_of.timetz().replace(tzinfo=None),
        history_lookup,
    )
    if residuals.size >= 20:
        lower_error, upper_error = np.quantile(residuals, [0.1, 0.9])
    else:
        lower_error = upper_error = None

    slot_hours = interval.total_seconds() / 3600
    forecast_points: list[dict[str, Any]] = []
    for index, timestamp in enumerate(target_times):
        prediction = float(predictions[index])
        forecast_points.append(
            {
                "time": timestamp.tz_convert(timezone.utc).isoformat(),
                "local_time": timestamp.isoformat(),
                "predicted_real_power_kw": round(prediction, 4),
                "lower_80_kw": (
                    round(prediction + float(lower_error), 4)
                    if lower_error is not None
                    else None
                ),
                "upper_80_kw": (
                    round(prediction + float(upper_error), 4)
                    if upper_error is not None
                    else None
                ),
            }
        )

    daily_energy_kwh = float(predictions.sum() * slot_hours)
    if daily_energy_errors.size >= 5:
        lower_energy_error, upper_energy_error = np.quantile(
            daily_energy_errors,
            [0.1, 0.9],
        )
        lower_energy = daily_energy_kwh + float(lower_energy_error)
        upper_energy = daily_energy_kwh + float(upper_energy_error)
    else:
        lower_energy = upper_energy = None

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    age_hours = max(0.0, (current_time - source_as_of).total_seconds() / 3600)
    observed = series.dropna()
    return {
        "model_name": "full_history_calendar_analog",
        "target_date": target_date.isoformat(),
        "timezone": timezone_name,
        "lead_days": lead_days,
        "source_as_of": source_as_of.isoformat(),
        "data_start": observed.index[0].isoformat(),
        "data_end": observed.index[-1].isoformat(),
        "data_age_hours": round(age_hours, 2),
        "stale_input": age_hours > STALE_AFTER_HOURS,
        "training_points": int(observed.size),
        "interval_minutes": interval_minutes,
        "forecast": forecast_points,
        "daily_energy_kwh": round(daily_energy_kwh, 3),
        "daily_energy_lower_80_kwh": (
            round(lower_energy, 3) if lower_energy is not None else None
        ),
        "daily_energy_upper_80_kwh": (
            round(upper_energy, 3) if upper_energy is not None else None
        ),
        "validation": validation,
    }
