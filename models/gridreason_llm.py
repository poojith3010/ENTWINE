"""Translate persisted GrCF counterfactuals into controlled operator alerts.

This module is the GridReason translation layer. It reads the most recent
uninterpreted event, computes deterministic feature deltas against a robust
expected-state baseline, and writes a short technical explanation back to
PostgreSQL. A local Transformers model can be enabled explicitly; otherwise a
conservative rule-based explanation is used and no physical condition is
invented.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from models.twin_data_connector import get_database_engine

LOGGER: Final[logging.Logger] = logging.getLogger("models.gridreason_llm")
DEFAULT_MODEL: Final[str] = os.getenv("GRIDREASON_MODEL", "distilgpt2")
MAX_ALERT_LENGTH: Final[int] = 480
FEATURE_NAMES: Final[tuple[str, ...]] = (
    "real_power_kw",
    "is_gap",
    "is_holiday",
    "is_weekend",
    "is_workhour",
    "apparent_power_kva",
    "current_avg_a",
    "frequency_hz",
    "power_factor_pct",
    "voltage_ll_avg_v",
)


class TextGenerator(Protocol):
    """Protocol implemented by a Transformers text-generation pipeline."""

    def __call__(self, prompt: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Generate text from a prompt."""


@dataclass(frozen=True)
class AnomalyEvent:
    """Database representation of an uninterpreted anomaly event."""

    event_time: pd.Timestamp
    meter_id: int | None
    detector_type: str
    counterfactual_data: np.ndarray
    observed_window: np.ndarray | None = None
    anomaly_id: int | None = None
    asset_code: str | None = None
    linked_events: tuple[str, ...] = ()
    feature_names: tuple[str, ...] | None = None


@dataclass(frozen=True)
class StateDelta:
    """Deterministic summary of observed-versus-counterfactual changes."""

    feature: str
    expected: float
    counterfactual: float
    delta: float
    relative_percent: float
    observed: float | None = None



def configure_logging() -> None:
    """Configure console logging for the GridReason translation process."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )



def ensure_explanation_column(connection: Connection) -> None:
    """Add the write-back column to anomaly events without changing existing data."""
    connection.execute(
        text(
            """
            ALTER TABLE anomaly_events
            ADD COLUMN IF NOT EXISTS natural_language_explanation TEXT
            """
        )
    )



def _decode_tensor_payload(
    payload: Any,
) -> tuple[np.ndarray, tuple[str, ...] | None]:
    """Decode a stored JSON tensor (either list[list] or {'features', 'values'})."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    feature_names: tuple[str, ...] | None = None
    if isinstance(payload, dict) and "values" in payload:
        raw_features = payload.get("features")
        if isinstance(raw_features, (list, tuple)) and raw_features:
            feature_names = tuple(str(col) for col in raw_features)
        tensor = np.asarray(payload["values"], dtype=np.float64)
    else:
        tensor = np.asarray(payload, dtype=np.float64)
    if tensor.ndim != 2 or tensor.shape[0] == 0:
        raise ValueError("tensor payload must be a non-empty 2D array.")
    return tensor, feature_names


def fetch_linked_operational_events(
    connection: Connection,
    *,
    event_ids: Sequence[int] | None = None,
    measurement_source_id: int | None = None,
    start_time: pd.Timestamp | None = None,
    end_time: pd.Timestamp | None = None,
    limit: int = 3,
) -> tuple[str, ...]:
    """Fetch concise labels for curated operational_events overlapping an episode."""
    rows: list[Any] = []
    if event_ids:
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT event_class, alarm_name, event_type, condition_text
                    FROM operational_events
                    WHERE event_id = ANY(:event_ids)
                    ORDER BY start_time_ist ASC NULLS LAST
                    LIMIT :lim
                    """
                ),
                {"event_ids": list(event_ids), "lim": limit},
            ).mappings()
        )
    elif measurement_source_id is not None and start_time is not None:
        win_start = start_time - pd.Timedelta(minutes=30)
        win_end = (end_time or start_time) + pd.Timedelta(minutes=30)
        rows = list(
            connection.execute(
                text(
                    """
                    SELECT event_class, alarm_name, event_type, condition_text
                    FROM operational_events
                    WHERE measurement_source_id = :ms_id
                      AND start_time_ist BETWEEN :win_start AND :win_end
                    ORDER BY start_time_ist ASC
                    LIMIT :lim
                    """
                ),
                {
                    "ms_id": int(measurement_source_id),
                    "win_start": win_start.to_pydatetime(),
                    "win_end": win_end.to_pydatetime(),
                    "lim": limit,
                },
            ).mappings()
        )

    labels: list[str] = []
    for row in rows:
        name = row["alarm_name"] or row["event_type"] or row["condition_text"] or row["event_class"]
        if name:
            labels.append(str(name).strip())
    return tuple(labels)


def fetch_latest_uninterpreted_event(connection: Connection) -> AnomalyEvent | None:
    """Fetch and decode the newest anomaly that has counterfactual data but no explanation."""
    result = connection.execute(
        text(
            """
            SELECT anomaly_id, time, meter_id, measurement_source_id, asset_code,
                   start_time, end_time, detector_type, counterfactual_data,
                   observed_window, correlated_event_ids
            FROM anomaly_events
            WHERE natural_language_explanation IS NULL
              AND counterfactual_data IS NOT NULL
            ORDER BY time DESC
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """
        )
    )
    row = result.mappings().first()
    if row is None:
        return None

    counterfactual, cf_features = _decode_tensor_payload(row["counterfactual_data"])
    observed_window: np.ndarray | None = None
    obs_features: tuple[str, ...] | None = None
    if row["observed_window"] is not None:
        observed_window, obs_features = _decode_tensor_payload(row["observed_window"])

    timestamp = pd.Timestamp(row["time"])
    timestamp = (
        timestamp.tz_localize("UTC")
        if timestamp.tzinfo is None
        else timestamp.tz_convert("UTC")
    )
    start_ts = pd.Timestamp(row["start_time"]) if row["start_time"] is not None else timestamp
    end_ts = pd.Timestamp(row["end_time"]) if row["end_time"] is not None else timestamp
    linked_events = fetch_linked_operational_events(
        connection,
        event_ids=row["correlated_event_ids"],
        measurement_source_id=row["measurement_source_id"],
        start_time=start_ts,
        end_time=end_ts,
    )
    return AnomalyEvent(
        event_time=timestamp,
        meter_id=int(row["meter_id"]) if row["meter_id"] is not None else None,
        detector_type=str(row["detector_type"]),
        counterfactual_data=counterfactual,
        observed_window=observed_window,
        anomaly_id=int(row["anomaly_id"]) if row["anomaly_id"] is not None else None,
        asset_code=str(row["asset_code"]) if row["asset_code"] is not None else None,
        linked_events=linked_events,
        feature_names=obs_features or cf_features,
    )



def _feature_names(
    feature_count: int,
    feature_names: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Return stable names for the stored tensor width."""
    if feature_names is not None and len(feature_names) == feature_count:
        return tuple(str(col) for col in feature_names)
    if feature_count <= len(FEATURE_NAMES):
        return FEATURE_NAMES[:feature_count]
    return FEATURE_NAMES + tuple(
        f"feature_{index}" for index in range(len(FEATURE_NAMES), feature_count)
    )



def calculate_state_deltas(
    counterfactual: np.ndarray,
    observed: np.ndarray | None = None,
    feature_names: Sequence[str] | None = None,
) -> list[StateDelta]:
    """Compare observed state against GrCF counterfactual normal state.

    When ``observed`` is provided (Phase 3+ episode path), ``delta`` equals
    ``observed_mean - counterfactual_mean`` so positive deltas indicate excess
    over counterfactual normal values. When ``observed`` is omitted (legacy
    v1 fallback), compares mean against median across the counterfactual window.
    """
    names = _feature_names(counterfactual.shape[1], feature_names=feature_names)
    cf_mean = np.nanmean(counterfactual, axis=0)
    deltas: list[StateDelta] = []

    if observed is not None:
        if observed.shape != counterfactual.shape:
            raise ValueError(
                f"observed shape {observed.shape} must match counterfactual {counterfactual.shape}."
            )
        obs_mean = np.nanmean(observed, axis=0)
        for name, obs_val, cf_val in zip(names, obs_mean, cf_mean):
            if not np.isfinite(obs_val) or not np.isfinite(cf_val):
                continue
            delta = float(obs_val - cf_val)
            relative = float(100.0 * delta / (abs(cf_val) + 1e-9))
            deltas.append(
                StateDelta(
                    feature=name,
                    expected=float(cf_val),
                    counterfactual=float(cf_val),
                    delta=delta,
                    relative_percent=relative,
                    observed=float(obs_val),
                )
            )
        return deltas

    expected_state = np.nanmedian(counterfactual, axis=0)
    for name, expected, actual in zip(names, expected_state, cf_mean):
        if not np.isfinite(expected) or not np.isfinite(actual):
            continue
        delta = float(actual - expected)
        relative = float(100.0 * delta / (abs(expected) + 1e-9))
        deltas.append(
            StateDelta(
                feature=name,
                expected=float(expected),
                counterfactual=float(actual),
                delta=delta,
                relative_percent=relative,
            )
        )
    return deltas



def build_prompt(event: AnomalyEvent, deltas: list[StateDelta]) -> str:
    """Build the strict, short GridReason triage prompt."""
    delta_lines = "\n".join(
        f"- {item.feature}: expected={item.expected:.4f}; "
        f"counterfactual={item.counterfactual:.4f}; "
        f"delta={item.delta:+.4f} ({item.relative_percent:+.2f}%)"
        for item in deltas
    )
    return (
        "SYSTEM: You are GridReason, a deterministic energy-grid triage formatter.\n"
        "Output exactly one technical alert of at most 45 words.\n"
        "Use only the measurements supplied below. Do not diagnose equipment, "
        "infer causes, recommend actions, or invent conditions.\n"
        "Use cautious language: 'observed deviation' and 'requires operator review'.\n"
        "Include meter, UTC time, detector, and the two largest absolute deltas.\n\n"
        f"METER_ID: {event.meter_id}\n"
        f"UTC_TIME: {event.event_time.isoformat()}\n"
        f"DETECTOR: {event.detector_type}\n"
        "STATE_DELTAS:\n"
        f"{delta_lines}\n\n"
        "ALERT:"
    )



def _largest_deltas(deltas: list[StateDelta], count: int = 2) -> list[StateDelta]:
    """Return the largest finite absolute relative changes."""
    return sorted(deltas, key=lambda item: abs(item.relative_percent), reverse=True)[:count]



def build_deterministic_alert(event: AnomalyEvent, deltas: list[StateDelta]) -> str:
    """Create a conservative technical alert without generative speculation."""
    largest = _largest_deltas(deltas)
    differences = "; ".join(
        f"{item.feature} {item.delta:+.4f} ({item.relative_percent:+.2f}%)"
        for item in largest
    )
    if not differences:
        differences = "no finite feature delta available"
    subject = (
        f"asset={event.asset_code}"
        if event.asset_code
        else f"meter_id={event.meter_id}"
    )
    event_note = (
        f" | linked_events={','.join(event.linked_events[:2])}"
        if event.linked_events
        else ""
    )
    return (
        f"CAFA/GrCF alert | {subject} | "
        f"time={event.event_time.isoformat()} | detector={event.detector_type} | "
        f"observed deviation: {differences}{event_note}; requires operator review."
    )[:MAX_ALERT_LENGTH]



def load_text_generator(model_name: str = DEFAULT_MODEL) -> TextGenerator:
    """Load a local Transformers generator with deterministic decoding settings.

    The import is lazy because model weights are optional and may require a
    network download. Callers should use the deterministic fallback if loading
    fails or if no local model has been approved for deployment.
    """
    from transformers import pipeline

    generator = pipeline(
        "text-generation",
        model=model_name,
        device=-1,
    )
    return cast(TextGenerator, generator)



def generate_explanation(
    event: AnomalyEvent,
    deltas: list[StateDelta],
    generator: TextGenerator | None = None,
) -> str:
    """Generate and sanitize one deterministic technical triage alert."""
    fallback = build_deterministic_alert(event, deltas)
    if generator is None:
        return fallback
    prompt = build_prompt(event, deltas)
    try:
        outputs = generator(
            prompt,
            max_new_tokens=70,
            do_sample=False,
            temperature=0.0,
            top_p=1.0,
            return_full_text=False,
        )
        generated = str(outputs[0].get("generated_text", "")).strip()
        generated = re.sub(r"\s+", " ", generated)
        if not generated or len(generated) > MAX_ALERT_LENGTH:
            return fallback
        return generated
    except (RuntimeError, TypeError, ValueError, IndexError, KeyError) as exc:
        LOGGER.warning("Transformer generation failed; using deterministic alert: %s", exc)
        return fallback



def process_latest_event(
    engine: Engine | None = None,
    generator: TextGenerator | None = None,
) -> str | None:
    """Translate and persist the newest uninterpreted anomaly event."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
    try:
        with active_engine.begin() as connection:
            ensure_explanation_column(connection)
            event = fetch_latest_uninterpreted_event(connection)
            if event is None:
                LOGGER.info("No uninterpreted anomaly event found.")
                return None
            deltas = calculate_state_deltas(
                event.counterfactual_data,
                observed=event.observed_window,
                feature_names=event.feature_names,
            )
            explanation = generate_explanation(event, deltas, generator)
            if event.anomaly_id is not None:
                connection.execute(
                    text(
                        """
                        UPDATE anomaly_events
                        SET natural_language_explanation = :explanation,
                            explanation_status = 'done'
                        WHERE anomaly_id = :anomaly_id
                          AND natural_language_explanation IS NULL
                        """
                    ),
                    {
                        "explanation": explanation,
                        "anomaly_id": event.anomaly_id,
                    },
                )
            else:
                connection.execute(
                    text(
                        """
                        UPDATE anomaly_events
                        SET natural_language_explanation = :explanation
                        WHERE time = :event_time
                          AND meter_id = :meter_id
                          AND natural_language_explanation IS NULL
                        """
                    ),
                    {
                        "explanation": explanation,
                        "event_time": event.event_time.to_pydatetime(),
                        "meter_id": event.meter_id,
                    },
                )
            LOGGER.info("GridReason explanation saved for event at %s", event.event_time)
            return explanation
    except (SQLAlchemyError, ConnectionError, ValueError, TypeError) as exc:
        LOGGER.error("GridReason processing failed: %s", exc)
        raise
    finally:
        if owned_engine:
            active_engine.dispose()



def main() -> int:
    """Run GridReason using the deterministic fallback unless explicitly configured."""
    configure_logging()
    try:
        explanation = process_latest_event()
        if explanation is not None:
            LOGGER.info("GridReason alert: %s", explanation)
    except (SQLAlchemyError, ConnectionError, ValueError, TypeError) as exc:
        LOGGER.exception("GridReason execution failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
