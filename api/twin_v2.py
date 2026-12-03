"""FastAPI v2 router for ENTWINE digital twin state, checks, balance, sync, and SSE."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import PROJECT_ROOT, SESSION_FACTORY, get_db
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from registry.resolve import ASSET_CODE_TO_SOURCE, is_in_scope_asset, resolve_asset_code
from twin.forecast import forecast_real_power, forecast_target_date
from twin.scenarios.pf_correction import compute_pf_correction

router = APIRouter(prefix="/api/v2/twin", tags=["twin-v2"])

_REPLAY_PROC: subprocess.Popen[bytes] | None = None
_ACTIVE_SYNC_RUN_ID: str | None = None


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _ensure_utc(dt).isoformat()  # type: ignore[union-attr]


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = _iso_utc(v)
        elif isinstance(v, uuid.UUID):
            out[k] = str(v)
        elif hasattr(v, "__float__") and not isinstance(v, (int, bool)):
            out[k] = float(v)
        else:
            out[k] = v
    return out


def _resolve_in_scope_or_404(asset_code: str) -> str:
    canonical = resolve_asset_code(asset_code)
    if not is_in_scope_asset(canonical):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Asset '{asset_code}' (resolved='{canonical}') is unknown or out of scope "
                "for the Powerhouse 1 digital twin."
            ),
        )
    return canonical


class SyncStartRequest(BaseModel):
    start: datetime | None = None
    end: datetime | None = None
    speed: float = Field(default=0.0, ge=0.0)


class PfCorrectionRequest(BaseModel):
    asset_code: str
    start: datetime
    end: datetime
    target_pf: float = Field(..., gt=0.0, le=1.0)


@router.get("/state")
async def get_all_twin_state(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    """Return latest ``twin_state`` rows for all nine in-scope sources."""
    cols_sql = ", ".join(f"ts.{c}" for c in INTERVAL_METRIC_COLUMNS)
    query = text(
        f"""
        SELECT
            ts.measurement_source_id,
            ms.source_name,
            ms.entwine_asset_code AS asset_code,
            ts.asset_kind,
            ts.source_mode,
            ts.as_of_time,
            {cols_sql},
            ts.expected_real_power_kw,
            ts.expected_basis,
            ts.residual_kw,
            ts.health_score,
            ts.staleness_sec,
            ts.data_quality_flag,
            ts.source_status,
            ts.active_alarm_count,
            ts.sync_run_id,
            ts.updated_at
        FROM twin_state ts
        JOIN measurement_sources ms
          ON ms.measurement_source_id = ts.measurement_source_id
        ORDER BY ts.measurement_source_id ASC
        """
    )
    try:
        res = await db.execute(query)
        rows = [_serialize_row(dict(r)) for r in res.mappings().all()]
        return rows
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/state/{asset_code}")
async def get_asset_twin_state(
    asset_code: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return latest ``twin_state`` for one in-scope asset (accepts legacy ``PH-A-MAIN``)."""
    canonical = _resolve_in_scope_or_404(asset_code)
    cols_sql = ", ".join(f"ts.{c}" for c in INTERVAL_METRIC_COLUMNS)
    query = text(
        f"""
        SELECT
            ts.measurement_source_id,
            ms.source_name,
            ms.entwine_asset_code AS asset_code,
            ts.asset_kind,
            ts.source_mode,
            ts.as_of_time,
            {cols_sql},
            ts.expected_real_power_kw,
            ts.expected_basis,
            ts.residual_kw,
            ts.health_score,
            ts.staleness_sec,
            ts.data_quality_flag,
            ts.source_status,
            ts.active_alarm_count,
            ts.sync_run_id,
            ts.updated_at
        FROM twin_state ts
        JOIN measurement_sources ms
          ON ms.measurement_source_id = ts.measurement_source_id
        WHERE ms.entwine_asset_code = :asset_code
        """
    )
    try:
        res = await db.execute(query, {"asset_code": canonical})
        row = res.mappings().first()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No twin_state row yet for '{canonical}'. Run a replay first.",
        )
    return _serialize_row(dict(row))


@router.get("/history/{asset_code}")
async def get_twin_history(
    asset_code: str,
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=5000),
    cursor: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return replicated ``twin_state_history`` rows with time-range + cursor pagination."""
    canonical = _resolve_in_scope_or_404(asset_code)
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    cursor_utc = _ensure_utc(cursor)
    if start_utc is not None and end_utc is not None and start_utc > end_utc:
        raise HTTPException(status_code=422, detail="start must be <= end.")

    cols_sql = ", ".join(f"h.{c}" for c in INTERVAL_METRIC_COLUMNS)
    query = text(
        f"""
        SELECT
            h.time,
            h.measurement_source_id,
            ms.entwine_asset_code AS asset_code,
            {cols_sql},
            h.expected_real_power_kw,
            h.expected_basis,
            h.residual_kw,
            h.data_quality_flag,
            h.sync_run_id
        FROM twin_state_history h
        JOIN measurement_sources ms
          ON ms.measurement_source_id = h.measurement_source_id
        WHERE ms.entwine_asset_code = :asset_code
          AND (CAST(:start_ts AS TIMESTAMPTZ) IS NULL OR h.time >= CAST(:start_ts AS TIMESTAMPTZ))
          AND (CAST(:end_ts AS TIMESTAMPTZ) IS NULL OR h.time <= CAST(:end_ts AS TIMESTAMPTZ))
          AND (CAST(:cursor_ts AS TIMESTAMPTZ) IS NULL OR h.time > CAST(:cursor_ts AS TIMESTAMPTZ))
        ORDER BY h.time ASC
        LIMIT :limit_plus_one
        """
    )
    try:
        res = await db.execute(
            query,
            {
                "asset_code": canonical,
                "start_ts": start_utc,
                "end_ts": end_utc,
                "cursor_ts": cursor_utc,
                "limit_plus_one": limit + 1,
            },
        )
        rows = [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = items[-1]["time"] if (has_more and items) else None
    return {
        "asset_code": canonical,
        "count": len(items),
        "next_cursor": next_cursor,
        "items": items,
    }


@router.get("/monthly/{asset_code}")
async def get_twin_monthly_history(
    asset_code: str,
    months: int = Query(default=24, ge=1, le=120),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return monthly averages from twin history, anchored to its latest reading."""
    canonical = _resolve_in_scope_or_404(asset_code)
    query = text(
        """
        WITH asset_history AS (
            SELECT h.time, h.real_power_kw, h.power_factor_pct
            FROM twin_state_history h
            JOIN measurement_sources ms
              ON ms.measurement_source_id = h.measurement_source_id
            WHERE ms.entwine_asset_code = :asset_code
        ),
        latest AS (
            SELECT MAX(time) AS max_time
            FROM asset_history
        )
        SELECT
            date_trunc('month', h.time AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month,
            AVG(h.real_power_kw) AS average_real_power_kw,
            AVG(h.power_factor_pct) AS average_power_factor_pct
        FROM asset_history h
        CROSS JOIN latest
        WHERE latest.max_time IS NOT NULL
          AND h.time >= latest.max_time - make_interval(months => :months)
        GROUP BY 1
        ORDER BY 1 ASC
        """
    )
    try:
        result = await db.execute(
            query,
            {"asset_code": canonical, "months": months},
        )
        return [_serialize_row(dict(row)) for row in result.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/forecast/{asset_code}")
async def get_twin_power_forecast(
    asset_code: str,
    target_date: date | None = Query(default=None),
    timezone_name: str = Query(default="Asia/Kolkata", alias="timezone"),
    horizon_hours: int = Query(default=24, ge=1, le=168),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Forecast from all available twin history for a target day or short horizon."""
    canonical = _resolve_in_scope_or_404(asset_code)
    query = text(
        """
        WITH latest AS (
            SELECT MAX(h.time) AS max_time
            FROM twin_state_history h
            JOIN measurement_sources ms
              ON ms.measurement_source_id = h.measurement_source_id
            WHERE ms.entwine_asset_code = :asset_code
              AND h.real_power_kw IS NOT NULL
        )
        SELECT h.time, h.real_power_kw
        FROM twin_state_history h
        JOIN measurement_sources ms
          ON ms.measurement_source_id = h.measurement_source_id
        WHERE ms.entwine_asset_code = :asset_code
          AND h.real_power_kw IS NOT NULL
          AND h.time <= (SELECT max_time FROM latest)
        ORDER BY h.time ASC
        """
    )
    try:
        result = await db.execute(query, {"asset_code": canonical})
        history = [_serialize_row(dict(row)) for row in result.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    if not history:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No twin real-power history is available for '{canonical}'.",
        )
    try:
        if target_date is not None:
            forecast = forecast_target_date(
                history,
                target_date=target_date,
                timezone_name=timezone_name,
            )
        else:
            forecast = forecast_real_power(history, horizon_hours=horizon_hours)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"asset_code": canonical, **forecast}


@router.get("/checks")
async def get_twin_checks(
    asset_code: str | None = Query(default=None),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return warn/fail quality and physics check results."""
    canonical = _resolve_in_scope_or_404(asset_code) if asset_code else None
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    query = text(
        """
        SELECT
            tc.time,
            tc.measurement_source_id,
            ms.entwine_asset_code AS asset_code,
            tc.check_name,
            tc.status,
            tc.observed,
            tc.threshold,
            tc.detail,
            tc.sync_run_id
        FROM twin_checks tc
        JOIN measurement_sources ms
          ON ms.measurement_source_id = tc.measurement_source_id
        WHERE (CAST(:asset_code AS TEXT) IS NULL OR ms.entwine_asset_code = CAST(:asset_code AS TEXT))
          AND (CAST(:start_ts AS TIMESTAMPTZ) IS NULL OR tc.time >= CAST(:start_ts AS TIMESTAMPTZ))
          AND (CAST(:end_ts AS TIMESTAMPTZ) IS NULL OR tc.time <= CAST(:end_ts AS TIMESTAMPTZ))
        ORDER BY tc.time DESC, tc.measurement_source_id ASC
        LIMIT :limit
        """
    )
    try:
        res = await db.execute(
            query,
            {
                "asset_code": canonical,
                "start_ts": start_utc,
                "end_ts": end_utc,
                "limit": limit,
            },
        )
        return [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/energy-balance")
async def get_energy_balance(
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return system-level energy balance rows for both unconfirmed hypotheses."""
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    query = text(
        """
        SELECT
            time, hypothesis, main_vcb_kw, children_kw,
            residual_kw, residual_pct, children_present, children_expected, sync_run_id
        FROM twin_energy_balance
        WHERE (CAST(:start_ts AS TIMESTAMPTZ) IS NULL OR time >= CAST(:start_ts AS TIMESTAMPTZ))
          AND (CAST(:end_ts AS TIMESTAMPTZ) IS NULL OR time <= CAST(:end_ts AS TIMESTAMPTZ))
        ORDER BY time DESC, hypothesis ASC
        LIMIT :limit
        """
    )
    try:
        res = await db.execute(
            query,
            {"start_ts": start_utc, "end_ts": end_utc, "limit": limit},
        )
        return [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.post("/sync/start")
async def start_twin_sync(request: SyncStartRequest) -> dict[str, Any]:
    """Launch ``python -m twin.worker replay`` in a background subprocess and return immediately."""
    global _REPLAY_PROC, _ACTIVE_SYNC_RUN_ID

    if _REPLAY_PROC is not None and _REPLAY_PROC.poll() is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Replay worker is already running.",
        )

    sync_run_id = str(uuid.uuid4())
    cmd = [
        sys.executable,
        "-m",
        "twin.worker",
        "replay",
        "--speed",
        str(request.speed),
        "--sync-run-id",
        sync_run_id,
    ]
    if request.start is not None:
        cmd.extend(["--start", _iso_utc(request.start) or ""])
    if request.end is not None:
        cmd.extend(["--end", _iso_utc(request.end) or ""])

    env = {**os.environ, "PYTHONUTF8": "1"}
    _REPLAY_PROC = subprocess.Popen(cmd, cwd=str(Path(PROJECT_ROOT)), env=env)
    _ACTIVE_SYNC_RUN_ID = sync_run_id
    return {
        "sync_run_id": sync_run_id,
        "status": "starting",
        "speed": request.speed,
        "pid": _REPLAY_PROC.pid,
    }


@router.post("/sync/stop")
async def stop_twin_sync(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Terminate the active replay subprocess if running and report sync status."""
    global _REPLAY_PROC
    stopped_proc = False
    if _REPLAY_PROC is not None and _REPLAY_PROC.poll() is None:
        _REPLAY_PROC.terminate()
        try:
            _REPLAY_PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _REPLAY_PROC.kill()
        stopped_proc = True

    if stopped_proc and _ACTIVE_SYNC_RUN_ID:
        try:
            await db.execute(
                text(
                    """
                    UPDATE twin_sync_runs
                    SET status = 'stopped', finished_at = now()
                    WHERE sync_run_id = CAST(:rid AS UUID) AND status = 'running'
                    """
                ),
                {"rid": _ACTIVE_SYNC_RUN_ID},
            )
            await db.commit()
        except SQLAlchemyError:
            await db.rollback()

    return await get_twin_sync_status(db=db)


@router.get("/sync/status")
async def get_twin_sync_status(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Return the latest ``twin_sync_runs`` row plus worker liveness."""
    proc_alive = _REPLAY_PROC is not None and _REPLAY_PROC.poll() is None
    try:
        res = await db.execute(
            text(
                """
                SELECT sync_run_id, adapter, source_mode, speed_factor,
                       range_start, range_end, status, rows_applied, config,
                       started_at, finished_at, error
                FROM twin_sync_runs
                ORDER BY started_at DESC NULLS LAST
                LIMIT 1
                """
            )
        )
        row = res.mappings().first()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    if row is None:
        return {
            "sync_run_id": _ACTIVE_SYNC_RUN_ID,
            "status": "running" if proc_alive else "idle",
            "worker_alive": proc_alive,
        }
    out = _serialize_row(dict(row))
    out["worker_alive"] = proc_alive
    return out


@router.get("/stream")
async def stream_twin_state(
    poll_interval_sec: float = Query(default=0.5, ge=0.1, le=10.0),
    max_events: int | None = Query(default=None, ge=1, le=1000),
) -> StreamingResponse:
    """Server-Sent Events stream of ``twin_state`` updates during replay."""

    async def _event_gen():
        last_marker: tuple[str | None, str | None] | None = None
        emitted = 0
        while True:
            async with SESSION_FACTORY() as session:
                res = await session.execute(
                    text(
                        """
                        SELECT
                            ts.measurement_source_id,
                            ms.entwine_asset_code AS asset_code,
                            ts.as_of_time,
                            ts.real_power_kw,
                            ts.power_factor_pct,
                            ts.expected_real_power_kw,
                            ts.residual_kw,
                            ts.data_quality_flag,
                            ts.source_status,
                            ts.updated_at
                        FROM twin_state ts
                        JOIN measurement_sources ms
                          ON ms.measurement_source_id = ts.measurement_source_id
                        ORDER BY ts.measurement_source_id ASC
                        """
                    )
                )
                rows = [_serialize_row(dict(r)) for r in res.mappings().all()]

            max_as_of = max((r.get("as_of_time") or "" for r in rows), default="")
            max_upd = max((r.get("updated_at") or "" for r in rows), default="")
            marker = (max_as_of, max_upd)
            if last_marker is None or marker != last_marker:
                last_marker = marker
                payload = json.dumps(
                    {
                        "timestamp": _iso_utc(datetime.now(timezone.utc)),
                        "assets": rows,
                    }
                )
                yield f"event: twin_state\ndata: {payload}\n\n"
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    break
            else:
                yield ": keepalive\n\n"

            await asyncio.sleep(poll_interval_sec)

    return StreamingResponse(_event_gen(), media_type="text/event-stream")


# ── Phase 3: Intelligence, Jobs, Models, and Audit endpoints ──────────────────


@router.get("/anomalies")
async def list_twin_anomalies(
    asset_code: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    explanation_status: str | None = Query(default=None),
    ep_status: str | None = Query(default=None, alias="status"),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=2000),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """List CAFA anomaly episodes across in-scope meters and equipment."""
    canonical = _resolve_in_scope_or_404(asset_code) if asset_code else None
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)
    query = text(
        """
        SELECT
            ae.anomaly_id,
            ae.time,
            ae.meter_id,
            ae.measurement_source_id,
            ms.source_name,
            COALESCE(ms.entwine_asset_code, ae.asset_code) AS asset_code,
            ae.detector_type,
            ae.start_time,
            ae.end_time,
            ae.peak_time,
            ae.severity,
            ae.anomaly_score,
            ae.peak_residual_kw,
            ae.correlated_event_ids,
            ae.explanation_status,
            ae.model_id,
            ae.status,
            ae.natural_language_explanation
        FROM anomaly_events ae
        LEFT JOIN measurement_sources ms
          ON ms.measurement_source_id = ae.measurement_source_id
        WHERE (CAST(:asset_code AS TEXT) IS NULL OR ms.entwine_asset_code = CAST(:asset_code AS TEXT) OR ae.asset_code = CAST(:asset_code AS TEXT))
          AND (CAST(:severity AS TEXT) IS NULL OR ae.severity = CAST(:severity AS TEXT))
          AND (CAST(:expl_status AS TEXT) IS NULL OR ae.explanation_status = CAST(:expl_status AS TEXT))
          AND (CAST(:ep_status AS TEXT) IS NULL OR ae.status = CAST(:ep_status AS TEXT))
          AND (CAST(:start_ts AS TIMESTAMPTZ) IS NULL OR COALESCE(ae.start_time, ae.time) >= CAST(:start_ts AS TIMESTAMPTZ))
          AND (CAST(:end_ts AS TIMESTAMPTZ) IS NULL OR COALESCE(ae.end_time, ae.time) <= CAST(:end_ts AS TIMESTAMPTZ))
        ORDER BY COALESCE(ae.peak_time, ae.time) DESC, ae.anomaly_id DESC
        LIMIT :limit
        """
    )
    try:
        res = await db.execute(
            query,
            {
                "asset_code": canonical,
                "severity": severity,
                "expl_status": explanation_status,
                "ep_status": ep_status,
                "start_ts": start_utc,
                "end_ts": end_utc,
                "limit": limit,
            },
        )
        return [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/anomalies/{anomaly_id}")
async def get_twin_anomaly_detail(
    anomaly_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return full episode details, observed vs counterfactual tensors, causal graph, and alert."""
    query = text(
        """
        SELECT
            ae.*,
            ms.source_name,
            COALESCE(ms.entwine_asset_code, ae.asset_code) AS resolved_asset_code
        FROM anomaly_events ae
        LEFT JOIN measurement_sources ms
          ON ms.measurement_source_id = ae.measurement_source_id
        WHERE ae.anomaly_id = :aid
        """
    )
    try:
        res = await db.execute(query, {"aid": anomaly_id})
        row = res.mappings().first()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    if row is None:
        raise HTTPException(status_code=404, detail=f"Anomaly {anomaly_id} not found.")

    payload = _serialize_row(dict(row))
    if payload.get("resolved_asset_code"):
        payload["asset_code"] = payload.pop("resolved_asset_code")
    else:
        payload.pop("resolved_asset_code", None)

    corr_ids = row.get("correlated_event_ids") or []
    linked_events: list[dict[str, Any]] = []
    if corr_ids:
        try:
            ev_res = await db.execute(
                text(
                    """
                    SELECT event_id, event_class, alarm_name, event_type,
                           condition_text, start_time_ist, end_time_ist
                    FROM operational_events
                    WHERE event_id = ANY(:eids)
                    ORDER BY start_time_ist ASC NULLS LAST
                    """
                ),
                {"eids": list(corr_ids)},
            )
            linked_events = [_serialize_row(dict(r)) for r in ev_res.mappings().all()]
        except SQLAlchemyError:
            linked_events = []
    payload["linked_operational_events"] = linked_events
    return payload


@router.post("/anomalies/{anomaly_id}/explain", status_code=status.HTTP_202_ACCEPTED)
async def request_anomaly_explanation(
    anomaly_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Queue an async GrCF + GridReason job for ``anomaly_id`` (returns HTTP 202)."""
    try:
        ep_res = await db.execute(
            text(
                """
                SELECT anomaly_id, measurement_source_id, asset_code,
                       observed_window, explanation_status
                FROM anomaly_events
                WHERE anomaly_id = :aid
                """
            ),
            {"aid": anomaly_id},
        )
        ep = ep_res.mappings().first()
        if ep is None:
            raise HTTPException(status_code=404, detail=f"Anomaly {anomaly_id} not found.")
        if ep["observed_window"] is None or ep["measurement_source_id"] is None:
            raise HTTPException(
                status_code=422,
                detail=f"Anomaly {anomaly_id} has no observed_window for GrCF explanation.",
            )

        ms_id = int(ep["measurement_source_id"])
        grcf_res = await db.execute(
            text(
                """
                SELECT model_id
                FROM model_registry
                WHERE measurement_source_id = :ms_id
                  AND model_kind = 'grcf'
                  AND is_active = TRUE
                LIMIT 1
                """
            ),
            {"ms_id": ms_id},
        )
        if grcf_res.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=422,
                detail=f"No active GrCF model registered for {ep['asset_code']}.",
            )

        existing_res = await db.execute(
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
            {"aid": anomaly_id},
        )
        existing = existing_res.mappings().first()
        if existing is not None:
            return {
                "job_id": str(existing["job_id"]),
                "status": str(existing["status"]),
                "anomaly_id": anomaly_id,
                "reused": True,
            }

        job_id = str(uuid.uuid4())
        params = json.dumps(
            {
                "anomaly_id": anomaly_id,
                "measurement_source_id": ms_id,
                "asset_code": str(ep["asset_code"] or ""),
            }
        )
        await db.execute(
            text(
                """
                INSERT INTO twin_jobs (job_id, kind, status, params)
                VALUES (CAST(:jid AS uuid), 'grcf_explain', 'queued', CAST(:params AS jsonb))
                """
            ),
            {"jid": job_id, "params": params},
        )
        await db.execute(
            text(
                """
                UPDATE anomaly_events
                SET explanation_status = 'queued'
                WHERE anomaly_id = :aid
                """
            ),
            {"aid": anomaly_id},
        )
        await db.commit()
        return {
            "job_id": job_id,
            "status": "queued",
            "anomaly_id": anomaly_id,
            "reused": False,
        }
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/jobs/{job_id}")
async def get_twin_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return status and result reference for an async twin background job."""
    try:
        parsed = uuid.UUID(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid job_id UUID: {job_id}") from exc

    try:
        res = await db.execute(
            text(
                """
                SELECT job_id, kind, status, params, result_ref, error,
                       created_at, started_at, finished_at
                FROM twin_jobs
                WHERE job_id = CAST(:jid AS uuid)
                """
            ),
            {"jid": str(parsed)},
        )
        row = res.mappings().first()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    if row is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found.")
    return _serialize_row(dict(row))


@router.get("/models")
async def list_twin_models(
    active_only: bool = Query(default=True),
    asset_code: str | None = Query(default=None),
    model_kind: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return registered per-asset CAFA and GrCF models and metrics."""
    canonical = _resolve_in_scope_or_404(asset_code) if asset_code else None
    query = text(
        """
        SELECT
            mr.model_id,
            mr.measurement_source_id,
            ms.source_name,
            ms.entwine_asset_code AS asset_code,
            mr.model_kind,
            mr.version,
            mr.train_start,
            mr.train_end,
            mr.feature_list,
            mr.hyperparams,
            mr.metrics,
            mr.artifact_path,
            mr.artifact_sha256,
            mr.git_commit,
            mr.created_at,
            mr.is_active
        FROM model_registry mr
        JOIN measurement_sources ms
          ON ms.measurement_source_id = mr.measurement_source_id
        WHERE (NOT :active_only OR mr.is_active = TRUE)
          AND (CAST(:asset_code AS TEXT) IS NULL OR ms.entwine_asset_code = CAST(:asset_code AS TEXT))
          AND (CAST(:model_kind AS TEXT) IS NULL OR mr.model_kind = CAST(:model_kind AS TEXT))
        ORDER BY mr.measurement_source_id ASC, mr.model_kind ASC, mr.created_at DESC
        """
    )
    try:
        res = await db.execute(
            query,
            {
                "active_only": active_only,
                "asset_code": canonical,
                "model_kind": model_kind,
            },
        )
        return [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.get("/audit/cafa")
async def get_cafa_audit_results(
    asset_code: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return stratified CAFA out-of-sample metrics and audit gate status."""
    canonical = _resolve_in_scope_or_404(asset_code) if asset_code else None
    query = text(
        """
        SELECT
            audit_id, measurement_source_id, asset_code, stratum,
            rho, applicable, fault_metrics, recall_disparity,
            n_samples, status, detail, created_at
        FROM cafa_audit_results
        WHERE (CAST(:asset_code AS TEXT) IS NULL OR asset_code = CAST(:asset_code AS TEXT))
        ORDER BY measurement_source_id ASC NULLS LAST, asset_code ASC, audit_id ASC
        """
    )
    try:
        res = await db.execute(query, {"asset_code": canonical})
        return [_serialize_row(dict(r)) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc


@router.post("/whatif/pf-correction")
async def post_whatif_pf_correction(
    request: PfCorrectionRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Stateless advisory power-factor correction over replicated twin history."""
    canonical = _resolve_in_scope_or_404(request.asset_code)
    source_name = ASSET_CODE_TO_SOURCE[canonical]
    start_utc = _ensure_utc(request.start)
    end_utc = _ensure_utc(request.end)
    if start_utc is None or end_utc is None or end_utc < start_utc:
        raise HTTPException(status_code=422, detail="end must be >= start.")

    query = text(
        """
        SELECT t.time, t.real_power_kw, t.power_factor_pct
        FROM twin_state_history t
        JOIN measurement_sources ms
          ON ms.measurement_source_id = t.measurement_source_id
        WHERE ms.source_name = :sname
          AND t.time >= CAST(:start_ts AS TIMESTAMPTZ)
          AND t.time <= CAST(:end_ts AS TIMESTAMPTZ)
        ORDER BY t.time ASC
        """
    )
    try:
        res = await db.execute(
            query,
            {"sname": source_name, "start_ts": start_utc, "end_ts": end_utc},
        )
        rows = [dict(r) for r in res.mappings().all()]
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc

    return compute_pf_correction(
        rows,
        asset_code=canonical,
        target_pf=request.target_pf,
        start=start_utc,
        end=end_utc,
    )


@router.get("/topology")
async def get_twin_topology(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Return all 9 in-scope twin nodes (with live state) and ``twin_asset_edges``."""
    nodes_query = text(
        """
        SELECT
            ts.measurement_source_id,
            ms.source_name,
            ms.entwine_asset_code AS asset_code,
            ts.asset_kind,
            ts.source_mode,
            ts.as_of_time,
            ts.real_power_kw,
            ts.power_factor_pct,
            ts.expected_real_power_kw,
            ts.residual_kw,
            ts.data_quality_flag,
            ts.source_status,
            EXISTS (
                SELECT 1 FROM anomaly_events ae
                WHERE ae.measurement_source_id = ts.measurement_source_id
                  AND ts.as_of_time IS NOT NULL
                  AND ae.start_time IS NOT NULL
                  AND ae.end_time IS NOT NULL
                  AND ts.as_of_time BETWEEN ae.start_time AND ae.end_time
            ) AS anomaly_active
        FROM twin_state ts
        JOIN measurement_sources ms
          ON ms.measurement_source_id = ts.measurement_source_id
        ORDER BY ts.measurement_source_id ASC
        """
    )
    edges_query = text(
        """
        SELECT
            e.edge_id,
            e.parent_measurement_source_id,
            pm.entwine_asset_code AS parent_asset_code,
            pm.source_name AS parent_source_name,
            e.child_measurement_source_id,
            cm.entwine_asset_code AS child_asset_code,
            cm.source_name AS child_source_name,
            e.edge_type,
            e.confirmed,
            e.evidence,
            e.created_at
        FROM twin_asset_edges e
        JOIN measurement_sources pm
          ON pm.measurement_source_id = e.parent_measurement_source_id
        JOIN measurement_sources cm
          ON cm.measurement_source_id = e.child_measurement_source_id
        ORDER BY e.edge_id ASC
        """
    )
    try:
        n_res = await db.execute(nodes_query)
        e_res = await db.execute(edges_query)
        return {
            "nodes": [_serialize_row(dict(r)) for r in n_res.mappings().all()],
            "edges": [_serialize_row(dict(r)) for r in e_res.mappings().all()],
        }
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Twin database unavailable.") from exc
