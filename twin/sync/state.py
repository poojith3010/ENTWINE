"""Batch persistence writers for twin shadow-state tables."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

import psycopg2.extras

from models.twin_data_connector import INTERVAL_METRIC_COLUMNS

_HISTORY_COLS = (
    "time",
    "measurement_source_id",
    *INTERVAL_METRIC_COLUMNS,
    "expected_real_power_kw",
    "expected_basis",
    "residual_kw",
    "data_quality_flag",
    "sync_run_id",
)

_STATE_COLS = (
    "measurement_source_id",
    "asset_kind",
    "source_mode",
    "as_of_time",
    *INTERVAL_METRIC_COLUMNS,
    "expected_real_power_kw",
    "expected_basis",
    "residual_kw",
    "health_score",
    "staleness_sec",
    "data_quality_flag",
    "source_status",
    "active_alarm_count",
    "sync_run_id",
    "updated_at",
)


def write_history_batch(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Idempotently insert replicated history rows into ``twin_state_history``."""
    if not rows:
        return 0
    cols_sql = ", ".join(_HISTORY_COLS)
    tuples = [tuple(r[c] for c in _HISTORY_COLS) for r in rows]
    sql = (
        f"INSERT INTO twin_state_history ({cols_sql}) VALUES %s "
        "ON CONFLICT (time, measurement_source_id) DO NOTHING"
    )
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(cur, sql, tuples, page_size=1000)
        return cur.rowcount


def upsert_twin_state(conn: Any, state_rows: Iterable[Mapping[str, Any]]) -> None:
    """Upsert latest shadow-state rows in ``twin_state``."""
    rows = list(state_rows)
    if not rows:
        return
    cols_sql = ", ".join(_STATE_COLS)
    update_cols = [c for c in _STATE_COLS if c != "measurement_source_id"]
    update_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
    tuples = [tuple(r[c] for c in _STATE_COLS) for r in rows]
    sql = (
        f"INSERT INTO twin_state ({cols_sql}) VALUES %s "
        f"ON CONFLICT (measurement_source_id) DO UPDATE SET {update_sql}"
    )
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(cur, sql, tuples, page_size=100)


def write_checks_batch(conn: Any, check_rows: Sequence[tuple[Any, ...]]) -> None:
    """Persist warn/fail check rows idempotently into ``twin_checks``."""
    if not check_rows:
        return
    sql = """
        INSERT INTO twin_checks (
            time, measurement_source_id, check_name, status,
            observed, threshold, detail, sync_run_id
        ) VALUES %s
        ON CONFLICT (time, measurement_source_id, check_name) DO UPDATE SET
            status = EXCLUDED.status,
            observed = EXCLUDED.observed,
            threshold = EXCLUDED.threshold,
            detail = EXCLUDED.detail,
            sync_run_id = EXCLUDED.sync_run_id
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(cur, sql, check_rows, page_size=1000)


def write_balance_batch(conn: Any, balance_rows: Sequence[tuple[Any, ...]]) -> None:
    """Persist energy balance hypotheses idempotently into ``twin_energy_balance``."""
    if not balance_rows:
        return
    sql = """
        INSERT INTO twin_energy_balance (
            time, hypothesis, main_vcb_kw, children_kw,
            residual_kw, residual_pct, children_present, children_expected, sync_run_id
        ) VALUES %s
        ON CONFLICT (time, hypothesis) DO UPDATE SET
            main_vcb_kw = EXCLUDED.main_vcb_kw,
            children_kw = EXCLUDED.children_kw,
            residual_kw = EXCLUDED.residual_kw,
            residual_pct = EXCLUDED.residual_pct,
            children_present = EXCLUDED.children_present,
            children_expected = EXCLUDED.children_expected,
            sync_run_id = EXCLUDED.sync_run_id
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(cur, sql, balance_rows, page_size=1000)


def create_sync_run(
    conn: Any,
    sync_run_id: uuid.UUID,
    adapter_name: str,
    source_mode: str,
    speed_factor: float,
    range_start: datetime | None,
    range_end: datetime | None,
    config_payload: Mapping[str, Any],
    started_at: datetime,
) -> None:
    """Insert initial ``running`` audit row in ``twin_sync_runs``."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO twin_sync_runs (
                sync_run_id, adapter, source_mode, speed_factor,
                range_start, range_end, status, rows_applied, config, started_at
            ) VALUES (%s, %s, %s, %s, %s, %s, 'running', '{}'::jsonb, %s::jsonb, %s)
            """,
            (
                str(sync_run_id),
                adapter_name,
                source_mode,
                float(speed_factor),
                range_start,
                range_end,
                json.dumps(dict(config_payload)),
                started_at,
            ),
        )


def update_sync_run_progress(
    conn: Any,
    sync_run_id: uuid.UUID,
    rows_applied: Mapping[str, Any],
    status: str = "running",
    finished_at: datetime | None = None,
    error: str | None = None,
) -> None:
    """Update ``twin_sync_runs`` counters and completion status."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE twin_sync_runs
            SET status = %s,
                rows_applied = %s::jsonb,
                finished_at = COALESCE(%s, finished_at),
                error = %s
            WHERE sync_run_id = %s
            """,
            (
                status,
                json.dumps(dict(rows_applied)),
                finished_at,
                error,
                str(sync_run_id),
            ),
        )
