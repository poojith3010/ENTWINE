"""Persistent background job worker for async GrCF + GridReason explanations."""

from __future__ import annotations

import json
import logging
import time as time_mod
import uuid
from typing import Any, Final

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.grcf_explainer import explain_with_model
from models.gridreason_llm import (
    AnomalyEvent,
    _decode_tensor_payload,
    calculate_state_deltas,
    fetch_linked_operational_events,
    generate_explanation,
)
from models.registry import load_active_grcf_model
from models.twin_data_connector import get_database_engine

LOGGER: Final[logging.Logger] = logging.getLogger("twin.jobs")


def _build_causal_graph_json(
    causal_columns: list[str],
    causal_matrix: np.ndarray,
) -> dict[str, Any]:
    """Serialize Granger causality adjacency into nodes/edges JSON."""
    edges: list[dict[str, Any]] = []
    for i, cause in enumerate(causal_columns):
        for j, effect in enumerate(causal_columns):
            if i < causal_matrix.shape[0] and j < causal_matrix.shape[1]:
                weight = float(causal_matrix[i, j])
                if weight > 0:
                    edges.append({"cause": cause, "effect": effect, "weight": weight})
    return {"nodes": list(causal_columns), "edges": edges}


def _align_observed_to_model(
    obs_tensor: np.ndarray,
    obs_features: tuple[str, ...] | None,
    model_features: list[str],
) -> np.ndarray:
    """Align decoded observed window columns to ``model_features``."""
    if obs_features is None:
        if obs_tensor.shape[1] != len(model_features):
            raise ValueError(
                f"Observed feature width {obs_tensor.shape[1]} != model {len(model_features)}."
            )
        return obs_tensor
    if list(obs_features) == model_features:
        return obs_tensor
    idx_map = {col: idx for idx, col in enumerate(obs_features)}
    missing = [col for col in model_features if col not in idx_map]
    if missing:
        raise ValueError(f"Observed window missing required GrCF features: {missing}")
    return obs_tensor[:, [idx_map[col] for col in model_features]]


def enqueue_explain_job(engine: Engine, anomaly_id: int) -> dict[str, Any]:
    """Queue a ``grcf_explain`` job idempotently for ``anomaly_id``."""
    with engine.begin() as conn:
        ep = conn.execute(
            text(
                """
                SELECT anomaly_id, measurement_source_id, asset_code,
                       observed_window, explanation_status
                FROM anomaly_events
                WHERE anomaly_id = :aid
                """
            ),
            {"aid": int(anomaly_id)},
        ).mappings().first()
        if ep is None:
            raise LookupError(f"Anomaly episode {anomaly_id} not found.")
        if ep["observed_window"] is None:
            raise ValueError(f"Anomaly episode {anomaly_id} has no observed_window.")
        if ep["measurement_source_id"] is None:
            raise ValueError(f"Anomaly episode {anomaly_id} has no measurement_source_id.")

        existing = conn.execute(
            text(
                """
                SELECT job_id, status
                FROM twin_jobs
                WHERE kind = 'grcf_explain'
                  AND status IN ('queued', 'running')
                  AND (params->>'anomaly_id')::bigint = :aid
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"aid": int(anomaly_id)},
        ).mappings().first()
        if existing is not None:
            return {
                "job_id": str(existing["job_id"]),
                "status": str(existing["status"]),
                "anomaly_id": int(anomaly_id),
                "reused": True,
            }

        job_id = uuid.uuid4()
        params = {
            "anomaly_id": int(anomaly_id),
            "measurement_source_id": int(ep["measurement_source_id"]),
            "asset_code": str(ep["asset_code"] or ""),
        }
        conn.execute(
            text(
                """
                INSERT INTO twin_jobs (job_id, kind, status, params)
                VALUES (:jid, 'grcf_explain', 'queued', CAST(:params AS jsonb))
                """
            ),
            {"jid": str(job_id), "params": json.dumps(params)},
        )
        conn.execute(
            text(
                """
                UPDATE anomaly_events
                SET explanation_status = 'queued'
                WHERE anomaly_id = :aid
                """
            ),
            {"aid": int(anomaly_id)},
        )
        return {
            "job_id": str(job_id),
            "status": "queued",
            "anomaly_id": int(anomaly_id),
            "reused": False,
        }


def _execute_grcf_job(engine: Engine, job_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run GrCF + GridReason for a claimed ``grcf_explain`` job."""
    anomaly_id = int(params["anomaly_id"])
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT anomaly_id, time, meter_id, measurement_source_id, asset_code,
                       start_time, end_time, detector_type, observed_window,
                       correlated_event_ids
                FROM anomaly_events
                WHERE anomaly_id = :aid
                """
            ),
            {"aid": anomaly_id},
        ).mappings().first()
        if row is None:
            raise LookupError(f"anomaly_events missing anomaly_id={anomaly_id}")
        if row["observed_window"] is None:
            raise ValueError(f"anomaly_id={anomaly_id} has NULL observed_window")
        if row["measurement_source_id"] is None:
            raise ValueError(f"anomaly_id={anomaly_id} has NULL measurement_source_id")

        ms_id = int(row["measurement_source_id"])
        obs_raw, obs_features = _decode_tensor_payload(row["observed_window"])
        ts = pd.Timestamp(row["time"])
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        start_ts = pd.Timestamp(row["start_time"]) if row["start_time"] is not None else ts
        end_ts = pd.Timestamp(row["end_time"]) if row["end_time"] is not None else ts
        linked_events = fetch_linked_operational_events(
            conn,
            event_ids=row["correlated_event_ids"],
            measurement_source_id=ms_id,
            start_time=start_ts,
            end_time=end_ts,
        )

    grcf_entry = load_active_grcf_model(engine, ms_id)
    if grcf_entry is None:
        raise ValueError(
            f"No active GrCF model registered for {row['asset_code']} (source_id={ms_id})."
        )
    grcf_model_id, grcf_version, grcf_model = grcf_entry
    observed_aligned = _align_observed_to_model(
        obs_raw, obs_features, grcf_model.feature_columns
    )
    counterfactual = explain_with_model(grcf_model, observed_aligned)
    causal_graph = _build_causal_graph_json(
        grcf_model.causal_columns, grcf_model.causal_matrix
    )

    deltas = calculate_state_deltas(
        counterfactual,
        observed=observed_aligned,
        feature_names=grcf_model.feature_columns,
    )
    event = AnomalyEvent(
        event_time=ts,
        meter_id=int(row["meter_id"]) if row["meter_id"] is not None else None,
        detector_type=str(row["detector_type"]),
        counterfactual_data=counterfactual,
        observed_window=observed_aligned,
        anomaly_id=anomaly_id,
        asset_code=str(row["asset_code"]) if row["asset_code"] is not None else None,
        linked_events=linked_events,
        feature_names=tuple(grcf_model.feature_columns),
    )
    explanation = generate_explanation(event, deltas, generator=None)
    cf_payload = {
        "features": list(grcf_model.feature_columns),
        "values": counterfactual.tolist(),
    }

    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE anomaly_events
                SET counterfactual_data = CAST(:cf AS jsonb),
                    causal_graph = CAST(:cg AS jsonb),
                    natural_language_explanation = :expl,
                    explanation_status = 'done'
                WHERE anomaly_id = :aid
                """
            ),
            {
                "cf": json.dumps(cf_payload, allow_nan=False),
                "cg": json.dumps(causal_graph, allow_nan=False),
                "expl": explanation,
                "aid": anomaly_id,
            },
        )
    return {
        "anomaly_id": anomaly_id,
        "grcf_model_id": grcf_model_id,
        "grcf_version": grcf_version,
        "causal_edges": len(causal_graph["edges"]),
        "explanation_length": len(explanation),
    }


def run_job_once(engine: Engine | None = None) -> dict[str, Any] | None:
    """Claim one queued job with ``FOR UPDATE SKIP LOCKED`` and execute it."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
    try:
        with active_engine.begin() as conn:
            job = conn.execute(
                text(
                    """
                    SELECT job_id, kind, params
                    FROM twin_jobs
                    WHERE status = 'queued'
                    ORDER BY created_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """
                )
            ).mappings().first()
            if job is None:
                return None
            job_id = str(job["job_id"])
            kind = str(job["kind"])
            params = dict(job["params"] or {})
            conn.execute(
                text(
                    """
                    UPDATE twin_jobs
                    SET status = 'running', started_at = now()
                    WHERE job_id = :jid
                    """
                ),
                {"jid": job_id},
            )
            if kind == "grcf_explain" and "anomaly_id" in params:
                conn.execute(
                    text(
                        """
                        UPDATE anomaly_events
                        SET explanation_status = 'running'
                        WHERE anomaly_id = :aid
                        """
                    ),
                    {"aid": int(params["anomaly_id"])},
                )

        try:
            if kind == "grcf_explain":
                result_ref = _execute_grcf_job(active_engine, job_id, params)
            else:
                raise ValueError(f"Unsupported job kind: {kind}")

            with active_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        UPDATE twin_jobs
                        SET status = 'done',
                            result_ref = CAST(:res AS jsonb),
                            finished_at = now()
                        WHERE job_id = :jid
                        """
                    ),
                    {"jid": job_id, "res": json.dumps(result_ref)},
                )
            LOGGER.info("Job %s (%s) done: %s", job_id, kind, result_ref)
            return {"job_id": job_id, "kind": kind, "status": "done", "result": result_ref}
        except Exception as exc:
            LOGGER.exception("Job %s (%s) failed: %s", job_id, kind, exc)
            with active_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        UPDATE twin_jobs
                        SET status = 'failed',
                            error = :err,
                            finished_at = now()
                        WHERE job_id = :jid
                        """
                    ),
                    {"jid": job_id, "err": str(exc)},
                )
                if kind == "grcf_explain" and "anomaly_id" in params:
                    conn.execute(
                        text(
                            """
                            UPDATE anomaly_events
                            SET explanation_status = 'failed'
                            WHERE anomaly_id = :aid
                            """
                        ),
                        {"aid": int(params["anomaly_id"])},
                    )
            return {"job_id": job_id, "kind": kind, "status": "failed", "error": str(exc)}
    finally:
        if owned_engine:
            active_engine.dispose()


def process_jobs(
    *,
    once: bool = False,
    poll_interval_sec: float = 1.0,
    max_jobs: int | None = None,
    engine: Engine | None = None,
) -> list[dict[str, Any]]:
    """Run the ``twin_jobs`` worker either until empty (``once=True``) or continuously."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
    results: list[dict[str, Any]] = []
    try:
        while True:
            outcome = run_job_once(engine=active_engine)
            if outcome is not None:
                results.append(outcome)
                if max_jobs is not None and len(results) >= max_jobs:
                    break
                continue
            if once:
                break
            time_mod.sleep(poll_interval_sec)
        return results
    finally:
        if owned_engine:
            active_engine.dispose()
