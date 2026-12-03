"""Cached per-asset CAFA scoring and anomaly episode grouping for twin sync."""

from __future__ import annotations

import json
import logging
import time as time_mod
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Final, Mapping

import numpy as np
import pandas as pd

from models.cafa_detector import TARGET, score_cafa
from models.grcf_explainer import FEATURE_COLUMNS as GRCF_DEFAULT_FEATURES, SEQ_LEN, prepare_observed_window
from models.registry import (
    load_active_cafa_models,
    resolve_artifact_path,
)
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS, get_database_engine
from twin.config import EPISODE_GAP_TOLERANCE_SEC, GRCF_TOP_N, MODEL_LOOKBACK_ROWS

LOGGER: Final[logging.Logger] = logging.getLogger("twin.sync.scoring")
CAFA_DETECTOR_TYPE: Final[str] = "CAFA"


@dataclass
class _OpenEpisode:
    """In-memory accumulator for consecutive flagged intervals on one asset."""

    measurement_source_id: int
    meter_id: int | None
    asset_code: str
    model_id: int
    start_time: datetime
    end_time: datetime
    peak_time: datetime
    peak_score: float
    peak_residual_kw: float
    peak_zscore: float
    observed_window_payload: dict[str, Any] | None = None
    series_points: list[dict[str, Any]] = field(default_factory=list)


def _classify_severity(peak_score: float, peak_zscore: float) -> str:
    """Deterministic severity band from IF anomaly score and residual z-score."""
    abs_z = abs(peak_zscore) if np.isfinite(peak_zscore) else 0.0
    if peak_score >= 0.65 or abs_z >= 4.0:
        return "high"
    if peak_score >= 0.55 or abs_z >= 2.5:
        return "medium"
    return "low"


def _build_observed_payload(
    raw_rows: list[dict[str, Any]],
    feature_columns: list[str],
) -> dict[str, Any] | None:
    """Build JSON-serializable ``(SEQ_LEN, F)`` observed window tensor if full."""
    if len(raw_rows) < SEQ_LEN:
        return None
    tail = raw_rows[-SEQ_LEN:]
    frame = pd.DataFrame(tail)
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    frame = frame.set_index("time").sort_index()
    tensor = prepare_observed_window(
        frame, feature_columns=feature_columns, fill_missing_columns=False
    )
    return {
        "features": list(feature_columns),
        "values": tensor.tolist(),
    }


def _rows_to_telemetry_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Convert raw interval dictionaries into UTC-indexed telemetry DataFrame."""
    frame = pd.DataFrame(rows)
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    frame = frame.set_index("time").sort_index()
    for col in INTERVAL_METRIC_COLUMNS:
        if col not in frame.columns:
            frame[col] = np.nan
        else:
            frame[col] = pd.to_numeric(frame[col], errors="coerce").astype(float)
    return frame


class CachedCafaScorer:
    """Scores replicated twin ticks/batches using cached ``CafaModel`` artifacts.

    Never invokes ``fit_cafa`` or ``fit_grcf`` during scoring.
    """

    def __init__(self, conn: Any) -> None:
        self.models: dict[int, tuple[int, str, str, Any]] = {}
        self.grcf_features: dict[int, list[str]] = {}
        self.meter_ids: dict[int, int | None] = {}
        self.non_null_contexts: dict[int, deque[dict[str, Any]]] = {}
        self.raw_windows: dict[int, deque[dict[str, Any]]] = {}
        self.open_episodes: dict[int, _OpenEpisode] = {}
        self.episodes_upserted: int = 0
        self.ticks_scored: int = 0
        self.scoring_elapsed_sec: float = 0.0

        engine = get_database_engine()
        try:
            self.models = load_active_cafa_models(engine)
        finally:
            engine.dispose()

        if not self.models:
            LOGGER.info("No active CAFA models in model_registry; scoring disabled.")
            return

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ms.measurement_source_id, m.meter_id
                FROM measurement_sources ms
                LEFT JOIN meters m ON m.meter_code = ms.entwine_asset_code
                WHERE ms.measurement_source_id = ANY(%s)
                """,
                (list(self.models.keys()),),
            )
            for ms_id, meter_id in cur.fetchall():
                self.meter_ids[int(ms_id)] = int(meter_id) if meter_id is not None else None

            cur.execute(
                """
                SELECT measurement_source_id, feature_list, artifact_path
                FROM model_registry
                WHERE measurement_source_id = ANY(%s)
                  AND model_kind = 'grcf'
                  AND is_active = TRUE
                """,
                (list(self.models.keys()),),
            )
            for ms_id, feat_list, art_path in cur.fetchall():
                if isinstance(feat_list, list) and feat_list and resolve_artifact_path(art_path).exists():
                    self.grcf_features[int(ms_id)] = [str(c) for c in feat_list]

        for ms_id in self.models:
            self.non_null_contexts[ms_id] = deque(maxlen=MODEL_LOOKBACK_ROWS)
            self.raw_windows[ms_id] = deque(maxlen=SEQ_LEN)

    @property
    def has_models(self) -> bool:
        """True if at least one cached CAFA model is loaded."""
        return bool(self.models)

    def seed_context(self, conn: Any, before_ts: datetime | None) -> None:
        """Preload up to ``MODEL_LOOKBACK_ROWS`` non-null rows for incremental syncs."""
        if not self.models:
            return
        cols_sql = ", ".join(INTERVAL_METRIC_COLUMNS)
        with conn.cursor() as cur:
            for ms_id in self.models:
                if before_ts is not None:
                    cur.execute(
                        f"""
                        SELECT time, {cols_sql}
                        FROM twin_state_history
                        WHERE measurement_source_id = %s
                          AND time < %s
                          AND real_power_kw IS NOT NULL
                        ORDER BY time DESC
                        LIMIT %s
                        """,
                        (ms_id, before_ts, MODEL_LOOKBACK_ROWS),
                    )
                else:
                    cur.execute(
                        f"""
                        SELECT time, {cols_sql}
                        FROM twin_state_history
                        WHERE measurement_source_id = %s
                          AND real_power_kw IS NOT NULL
                        ORDER BY time DESC
                        LIMIT %s
                        """,
                        (ms_id, MODEL_LOOKBACK_ROWS),
                    )
                rows = list(reversed(cur.fetchall()))
                for r in rows:
                    rec = {"time": r[0]}
                    for idx, col in enumerate(INTERVAL_METRIC_COLUMNS):
                        rec[col] = r[1 + idx]
                    self.non_null_contexts[ms_id].append(rec)
                    self.raw_windows[ms_id].append(rec)

    def _correlate_events(
        self, conn: Any, ms_id: int, start_time: datetime, end_time: datetime
    ) -> list[int]:
        """Return matching ``operational_events.event_id`` within +/- 30 min."""
        win_start = start_time - timedelta(minutes=30)
        win_end = end_time + timedelta(minutes=30)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT event_id
                FROM operational_events
                WHERE measurement_source_id = %s
                  AND start_time_ist BETWEEN %s AND %s
                ORDER BY start_time_ist ASC
                LIMIT 20
                """,
                (ms_id, win_start, win_end),
            )
            return [int(r[0]) for r in cur.fetchall()]

    def _upsert_episode(self, conn: Any, ep: _OpenEpisode) -> None:
        """Persist one CAFA episode idempotently into ``anomaly_events``."""
        severity = _classify_severity(ep.peak_score, ep.peak_zscore)
        corr_ids = self._correlate_events(
            conn, ep.measurement_source_id, ep.start_time, ep.end_time
        )
        obs_json = (
            json.dumps(ep.observed_window_payload, allow_nan=False)
            if ep.observed_window_payload is not None
            else None
        )
        series_json = json.dumps(ep.series_points[:200], allow_nan=False)

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO anomaly_events (
                    time, meter_id, detector_type,
                    measurement_source_id, asset_code,
                    start_time, end_time, peak_time,
                    severity, anomaly_score, peak_residual_kw,
                    observed_window, residual_series, correlated_event_ids,
                    explanation_status, model_id, status
                ) VALUES (
                    %s, %s, %s,
                    %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    CAST(%s AS JSONB), CAST(%s AS JSONB), %s,
                    'not_requested', %s, 'new'
                )
                ON CONFLICT (measurement_source_id, start_time, detector_type)
                    WHERE measurement_source_id IS NOT NULL AND start_time IS NOT NULL
                DO UPDATE SET
                    time = EXCLUDED.time,
                    end_time = EXCLUDED.end_time,
                    peak_time = EXCLUDED.peak_time,
                    severity = EXCLUDED.severity,
                    anomaly_score = EXCLUDED.anomaly_score,
                    peak_residual_kw = EXCLUDED.peak_residual_kw,
                    observed_window = COALESCE(EXCLUDED.observed_window, anomaly_events.observed_window),
                    residual_series = EXCLUDED.residual_series,
                    correlated_event_ids = EXCLUDED.correlated_event_ids,
                    model_id = EXCLUDED.model_id
                """,
                (
                    ep.peak_time,
                    ep.meter_id,
                    CAFA_DETECTOR_TYPE,
                    ep.measurement_source_id,
                    ep.asset_code,
                    ep.start_time,
                    ep.end_time,
                    ep.peak_time,
                    severity,
                    float(ep.peak_score),
                    float(ep.peak_residual_kw),
                    obs_json,
                    series_json,
                    corr_ids or None,
                    ep.model_id,
                ),
            )
        self.episodes_upserted += 1

    def score_batch(self, conn: Any, history_rows: list[dict[str, Any]]) -> None:
        """Score a batch of replicated rows per asset and flush closed episodes."""
        if not self.models or not history_rows:
            return

        t_start = time_mod.monotonic()
        by_ms: dict[int, list[dict[str, Any]]] = {}
        for row in history_rows:
            ms_id = int(row["measurement_source_id"])
            if ms_id in self.models:
                by_ms.setdefault(ms_id, []).append(row)

        to_flush: list[_OpenEpisode] = []
        for ms_id, batch in by_ms.items():
            model_id, asset_code, _, model = self.models[ms_id]
            grcf_cols = self.grcf_features.get(ms_id, list(GRCF_DEFAULT_FEATURES))
            non_null_buf = self.non_null_contexts[ms_id]
            raw_win_buf = self.raw_windows[ms_id]

            # Track sliding SEQ_LEN raw history per timestamp cheaply; materialize DataFrame only if flagged.
            prior_raw = list(raw_win_buf)
            batch_sorted = sorted(batch, key=lambda r: r["time"])
            combined_rows = list(non_null_buf)
            raw_series = prior_raw + batch_sorted
            raw_index_by_ts: dict[datetime, int] = {}
            offset = len(prior_raw)
            for idx, row in enumerate(batch_sorted):
                raw_win_buf.append(row)
                ts_norm = (
                    row["time"].astimezone(timezone.utc)
                    if row["time"].tzinfo is not None
                    else row["time"].replace(tzinfo=timezone.utc)
                )
                raw_index_by_ts[ts_norm] = offset + idx
                if row.get(TARGET) is not None:
                    combined_rows.append(row)

            batch_first_ts = batch_sorted[0]["time"]
            for row in batch_sorted:
                if row.get(TARGET) is not None:
                    non_null_buf.append(row)

            if len(combined_rows) < 97:
                continue

            combined_df = _rows_to_telemetry_df(combined_rows)
            scored_df = score_cafa(model, combined_df)
            if scored_df.empty:
                continue

            batch_mask = scored_df.index >= pd.Timestamp(batch_first_ts).tz_convert("UTC")
            scored_batch = scored_df.loc[batch_mask]
            self.ticks_scored += len(scored_batch)

            for ts_idx, srow in scored_batch.iterrows():
                ts_dt = pd.Timestamp(ts_idx).tz_convert("UTC").to_pydatetime().astimezone(timezone.utc)
                flag = int(srow["cafa_if_flag"])
                ep = self.open_episodes.get(ms_id)

                if flag == 1:
                    score = float(srow.get("cafa_if_score", 0.0))
                    resid = float(srow["residual_kw"])
                    zscore = float(srow.get("residual_zscore", 0.0))
                    if not np.isfinite(score):
                        score = 0.0
                    if not np.isfinite(zscore):
                        zscore = 0.0
                    point = {
                        "time": ts_dt.isoformat(),
                        "actual_kw": round(float(srow[TARGET]), 4),
                        "predicted_kw": round(float(srow["predicted_power_kw"]), 4),
                        "residual_kw": round(resid, 4),
                        "score": round(score, 6),
                    }
                    obs_payload: dict[str, Any] | None = None
                    raw_pos = raw_index_by_ts.get(ts_dt)
                    if raw_pos is not None and raw_pos + 1 >= SEQ_LEN:
                        obs_payload = _build_observed_payload(
                            raw_series[raw_pos + 1 - SEQ_LEN : raw_pos + 1],
                            grcf_cols,
                        )

                    if (
                        ep is not None
                        and (ts_dt - ep.end_time).total_seconds() <= EPISODE_GAP_TOLERANCE_SEC
                    ):
                        ep.end_time = ts_dt
                        ep.series_points.append(point)
                        if (score > ep.peak_score) or (
                            score == ep.peak_score and abs(resid) > abs(ep.peak_residual_kw)
                        ):
                            ep.peak_time = ts_dt
                            ep.peak_score = score
                            ep.peak_residual_kw = resid
                            ep.peak_zscore = zscore
                            if obs_payload is not None:
                                ep.observed_window_payload = obs_payload
                    else:
                        if ep is not None:
                            to_flush.append(ep)
                        self.open_episodes[ms_id] = _OpenEpisode(
                            measurement_source_id=ms_id,
                            meter_id=self.meter_ids.get(ms_id),
                            asset_code=asset_code,
                            model_id=model_id,
                            start_time=ts_dt,
                            end_time=ts_dt,
                            peak_time=ts_dt,
                            peak_score=score,
                            peak_residual_kw=resid,
                            peak_zscore=zscore,
                            observed_window_payload=obs_payload,
                            series_points=[point],
                        )
                elif (
                    ep is not None
                    and (ts_dt - ep.end_time).total_seconds() > EPISODE_GAP_TOLERANCE_SEC
                ):
                    to_flush.append(self.open_episodes.pop(ms_id))

        for ep in to_flush:
            self._upsert_episode(conn, ep)

        self.scoring_elapsed_sec += time_mod.monotonic() - t_start

    def flush_all(self, conn: Any) -> None:
        """Persist any open episodes at the end of a sync run."""
        if not self.open_episodes:
            return
        for ep in list(self.open_episodes.values()):
            self._upsert_episode(conn, ep)
        self.open_episodes.clear()


def enqueue_top_grcf_jobs(conn: Any, top_n: int = GRCF_TOP_N) -> list[str]:
    """Queue GrCF explanation jobs for the top ``top_n`` episodes per asset.

    Skips episodes that are already queued, running, done, or lack an observed window.
    """
    if top_n <= 0:
        return []
    queued_ids: list[str] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH ranked AS (
                SELECT ae.anomaly_id, ae.measurement_source_id, ae.asset_code,
                       ROW_NUMBER() OVER (
                           PARTITION BY ae.measurement_source_id
                           ORDER BY ae.anomaly_score DESC NULLS LAST,
                                    ABS(ae.peak_residual_kw) DESC NULLS LAST,
                                    ae.start_time ASC
                       ) AS rn
                FROM anomaly_events ae
                JOIN model_registry mr
                  ON mr.measurement_source_id = ae.measurement_source_id
                 AND mr.model_kind = 'grcf'
                 AND mr.is_active = TRUE
                WHERE ae.measurement_source_id IS NOT NULL
                  AND ae.observed_window IS NOT NULL
                  AND ae.explanation_status = 'not_requested'
            )
            SELECT anomaly_id, measurement_source_id, asset_code
            FROM ranked
            WHERE rn <= %s
            ORDER BY measurement_source_id ASC, rn ASC
            """,
            (int(top_n),),
        )
        rows = cur.fetchall()
        for anomaly_id, ms_id, asset_code in rows:
            job_uuid = uuid.uuid4()
            cur.execute(
                """
                INSERT INTO twin_jobs (job_id, kind, status, params)
                VALUES (%s, 'grcf_explain', 'queued', CAST(%s AS JSONB))
                """,
                (
                    str(job_uuid),
                    json.dumps(
                        {
                            "anomaly_id": int(anomaly_id),
                            "measurement_source_id": int(ms_id),
                            "asset_code": str(asset_code),
                        }
                    ),
                ),
            )
            cur.execute(
                """
                UPDATE anomaly_events
                SET explanation_status = 'queued'
                WHERE anomaly_id = %s
                """,
                (int(anomaly_id),),
            )
            queued_ids.append(str(job_uuid))
    return queued_ids
