"""Continuous twin synchronization loop over a pluggable ``SourceAdapter``."""

from __future__ import annotations

import logging
import time as time_mod
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timezone
from threading import Event
from typing import Any, Callable, Mapping

import psycopg2
import pytz

from ingestion.config import get_dsn
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from twin.adapters.base import SourceAdapter, SourceDescriptor
from twin.balance import compute_energy_balance_for_tick
from twin.config import (
    BASELINE_EXCLUDED_SOURCES,
    BASELINE_SOURCE_TAG,
    ENABLE_APPARENT_POWER_CHECKS,
    GRCF_TOP_N,
    MODEL_LOOKBACK_ROWS,
    SYNC_BATCH_SIZE,
)
from twin.sync.checks import evaluate_row_checks
from twin.sync.scoring import CachedCafaScorer, enqueue_top_grcf_jobs
from twin.sync.state import (
    create_sync_run,
    update_sync_run_progress,
    upsert_twin_state,
    write_balance_batch,
    write_checks_batch,
    write_history_batch,
)

LOGGER = logging.getLogger("twin.sync.loop")
_IST = pytz.timezone("Asia/Kolkata")


@dataclass(frozen=True)
class SyncResult:
    """Summary returned by ``run_sync``."""

    sync_run_id: str
    status: str
    ticks_processed: int
    rows_replicated: int
    checks_flagged: int
    balance_rows: int
    elapsed_sec: float


def _load_baselines(
    conn: Any, source_ids: list[int]
) -> tuple[dict[tuple[int, int], float], dict[int, tuple[date, date]]]:
    """Load hour-of-week p50 baselines and derivation date windows from DB."""
    how_p50: dict[tuple[int, int], float] = {}
    windows: dict[int, tuple[date, date]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT measurement_source_id, parameter_name, parameter_value, valid_from, valid_to
            FROM baseline_parameters
            WHERE measurement_source_id = ANY(%s)
              AND source = %s
              AND parameter_name LIKE 'how_%%_kw_p50'
            """,
            (source_ids, BASELINE_SOURCE_TAG),
        )
        for ms_id, pname, pval, vfrom, vto in cur.fetchall():
            # parameter_name format: how_000_kw_p50
            slot = int(pname.split("_")[1])
            how_p50[(int(ms_id), slot)] = float(pval)
            if vfrom is not None and vto is not None:
                windows[int(ms_id)] = (vfrom, vto)
    return how_p50, windows


def _operational_events_summary(conn: Any, source_ids: list[int]) -> dict[str, int]:
    """Summarize mapped vs unmapped operational_events for audit provenance."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE measurement_source_id = ANY(%s)) AS mapped_in_scope,
                COUNT(*) FILTER (WHERE measurement_source_id IS NULL) AS unmapped
            FROM operational_events
            """,
            (source_ids,),
        )
        total, mapped, unmapped = cur.fetchone()
    return {
        "total": int(total),
        "mapped_in_scope": int(mapped),
        "unmapped": int(unmapped),
        "mapped_out_of_scope": int(total - mapped - unmapped),
    }


def _load_prior_context(
    conn: Any,
    sources: list[SourceDescriptor],
    before_ts: datetime | None,
) -> tuple[
    dict[int, deque[dict[str, Any]]],
    dict[int, tuple[datetime, Mapping[str, Any]]],
    dict[int, dict[str, Any]],
]:
    """Rebuild rolling context and previous observations from ``twin_state_history``."""
    contexts: dict[int, deque[dict[str, Any]]] = {
        s.measurement_source_id: deque(maxlen=MODEL_LOOKBACK_ROWS) for s in sources
    }
    prev_obs: dict[int, tuple[datetime, Mapping[str, Any]]] = {}
    state_by_ms: dict[int, dict[str, Any]] = {}

    cols_sql = ", ".join(INTERVAL_METRIC_COLUMNS)
    with conn.cursor() as cur:
        for s in sources:
            ms_id = s.measurement_source_id
            if before_ts is not None:
                cur.execute(
                    f"""
                    SELECT time, {cols_sql}
                    FROM twin_state_history
                    WHERE measurement_source_id = %s AND time < %s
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
                    ORDER BY time DESC
                    LIMIT %s
                    """,
                    (ms_id, MODEL_LOOKBACK_ROWS),
                )
            hist_rows = list(reversed(cur.fetchall()))
            for hr in hist_rows:
                row_dict: dict[str, Any] = {"time": hr[0]}
                for idx, col in enumerate(INTERVAL_METRIC_COLUMNS):
                    row_dict[col] = hr[1 + idx]
                contexts[ms_id].append(row_dict)
            if hist_rows:
                last_hr = hist_rows[-1]
                prev_obs[ms_id] = (
                    last_hr[0],
                    {col: last_hr[1 + idx] for idx, col in enumerate(INTERVAL_METRIC_COLUMNS)},
                )

        cur.execute(
            f"""
            SELECT measurement_source_id, asset_kind, source_mode, as_of_time, {cols_sql},
                   expected_real_power_kw, expected_basis, residual_kw, health_score,
                   staleness_sec, data_quality_flag, source_status, active_alarm_count,
                   sync_run_id, updated_at
            FROM twin_state
            """
        )
        state_cols = (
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
        for row in cur.fetchall():
            rec = {col: row[idx] for idx, col in enumerate(state_cols)}
            state_by_ms[int(rec["measurement_source_id"])] = rec

    return contexts, prev_obs, state_by_ms


def _empty_state_row(
    desc: SourceDescriptor,
    source_mode: str,
    sync_run_id: str,
    now_utc: datetime,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "measurement_source_id": desc.measurement_source_id,
        "asset_kind": desc.asset_kind,
        "source_mode": source_mode,
        "as_of_time": None,
        "expected_real_power_kw": None,
        "expected_basis": None,
        "residual_kw": None,
        "health_score": None,
        "staleness_sec": None,
        "data_quality_flag": None,
        "source_status": "no_data",
        "active_alarm_count": None,
        "sync_run_id": sync_run_id,
        "updated_at": now_utc,
    }
    for col in INTERVAL_METRIC_COLUMNS:
        row[col] = None
    return row


def run_sync(
    adapter: SourceAdapter,
    start: datetime | None = None,
    end: datetime | None = None,
    speed_factor: float = 0.0,
    dsn: str | None = None,
    sync_run_id: uuid.UUID | None = None,
    stop_event: Event | None = None,
    batch_size: int = SYNC_BATCH_SIZE,
    tick_scorer: Callable[[int, datetime, deque[dict[str, Any]], dict[str, Any]], None] | None = None,
    enable_scoring: bool = True,
) -> SyncResult:
    """Execute the twin sync loop over ``adapter`` and persist shadow state."""
    t0 = time_mod.monotonic()
    run_uuid = sync_run_id or uuid.uuid4()
    run_id_str = str(run_uuid)
    dsn = dsn or get_dsn()

    sources = adapter.sources()
    if len(sources) != 9:
        raise RuntimeError(f"Expected 9 in-scope sources, got {len(sources)}")

    desc_by_id = {s.measurement_source_id: s for s in sources}
    source_ids = [s.measurement_source_id for s in sources]
    last_ts_by_id = {s.measurement_source_id: adapter.last_timestamp(s) for s in sources}

    if hasattr(adapter, "data_bounds") and (start is None or end is None):
        b_start, b_end = adapter.data_bounds()
        range_start = start or b_start
        range_end = end or b_end
    else:
        range_start = start
        range_end = end

    conn = psycopg2.connect(dsn)
    conn.autocommit = False

    ticks_processed = 0
    rows_replicated = 0
    checks_flagged = 0
    balance_rows_written = 0
    per_source_counts: dict[str, int] = {s.source_name: 0 for s in sources}
    check_counts: dict[str, int] = {}
    flag_counts: dict[str, int] = {}

    try:
        started_at = datetime.now(timezone.utc)
        how_p50, baseline_windows = _load_baselines(conn, source_ids)
        events_meta = _operational_events_summary(conn, source_ids)
        contexts, prev_obs, existing_state = _load_prior_context(conn, sources, start)
        cafa_scorer = CachedCafaScorer(conn) if enable_scoring else None
        if cafa_scorer is not None and cafa_scorer.has_models and start is not None:
            cafa_scorer.seed_context(conn, start)

        state_map: dict[int, dict[str, Any]] = {}
        for s in sources:
            ms_id = s.measurement_source_id
            if ms_id in existing_state and start is not None:
                state_map[ms_id] = dict(existing_state[ms_id])
            else:
                state_map[ms_id] = _empty_state_row(s, adapter.mode, run_id_str, started_at)

        # Ensure all 9 twin_state rows exist immediately
        upsert_twin_state(conn, state_map.values())
        create_sync_run(
            conn=conn,
            sync_run_id=run_uuid,
            adapter_name=adapter.name,
            source_mode=adapter.mode,
            speed_factor=speed_factor,
            range_start=range_start,
            range_end=range_end,
            config_payload={
                "batch_size": batch_size,
                "enable_apparent_power_checks": ENABLE_APPARENT_POWER_CHECKS,
            },
            started_at=started_at,
        )
        conn.commit()

        history_buf: list[dict[str, Any]] = []
        checks_buf: list[tuple[Any, ...]] = []
        balance_buf: list[tuple[Any, ...]] = []
        prev_tick_ts: datetime | None = None
        effective_batch = 1 if speed_factor > 0 else max(1, batch_size)

        queued_jobs_count = 0

        def _flush_batch(final_status: str = "running", finished_at: datetime | None = None) -> None:
            nonlocal rows_replicated, checks_flagged, balance_rows_written, queued_jobs_count
            if history_buf:
                if cafa_scorer is not None and cafa_scorer.has_models:
                    cafa_scorer.score_batch(conn, history_buf)
                write_history_batch(conn, history_buf)
                rows_replicated += len(history_buf)
                history_buf.clear()
            if final_status == "done" and cafa_scorer is not None and cafa_scorer.has_models:
                cafa_scorer.flush_all(conn)
                queued_jobs_count = len(enqueue_top_grcf_jobs(conn, top_n=GRCF_TOP_N))
            if checks_buf:
                write_checks_batch(conn, checks_buf)
                checks_flagged += len(checks_buf)
                checks_buf.clear()
            if balance_buf:
                write_balance_batch(conn, balance_buf)
                balance_rows_written += len(balance_buf)
                balance_buf.clear()
            upsert_twin_state(conn, state_map.values())
            scoring_meta: dict[str, Any] = {}
            if cafa_scorer is not None and cafa_scorer.has_models:
                ms_per_tick = (
                    (cafa_scorer.scoring_elapsed_sec * 1000.0) / cafa_scorer.ticks_scored
                    if cafa_scorer.ticks_scored > 0
                    else 0.0
                )
                scoring_meta = {
                    "ticks_scored": cafa_scorer.ticks_scored,
                    "episodes_upserted": cafa_scorer.episodes_upserted,
                    "scoring_elapsed_sec": round(cafa_scorer.scoring_elapsed_sec, 4),
                    "scoring_ms_per_tick": round(ms_per_tick, 4),
                    "grcf_jobs_queued": queued_jobs_count,
                }
            update_sync_run_progress(
                conn,
                run_uuid,
                rows_applied={
                    "ticks_processed": ticks_processed,
                    "rows_replicated": rows_replicated,
                    "checks_flagged": checks_flagged,
                    "balance_rows": balance_rows_written,
                    "per_source": per_source_counts,
                    "check_counts": check_counts,
                    "flag_counts": flag_counts,
                    "operational_events": events_meta,
                    "intelligence": scoring_meta,
                },
                status=final_status,
                finished_at=finished_at,
            )
            conn.commit()

        for tick in adapter.ticks(start=start, end=end):
            if stop_event is not None and stop_event.is_set():
                _flush_batch(final_status="stopped", finished_at=datetime.now(timezone.utc))
                return SyncResult(
                    sync_run_id=run_id_str,
                    status="stopped",
                    ticks_processed=ticks_processed,
                    rows_replicated=rows_replicated,
                    checks_flagged=checks_flagged,
                    balance_rows=balance_rows_written,
                    elapsed_sec=time_mod.monotonic() - t0,
                )

            if speed_factor > 0 and prev_tick_ts is not None:
                dt_real = (tick.time - prev_tick_ts).total_seconds() / speed_factor
                if dt_real > 0:
                    time_mod.sleep(min(dt_real, 2.0))
            prev_tick_ts = tick.time

            now_utc = datetime.now(timezone.utc)
            ist_dt = tick.time.astimezone(_IST)
            ist_slot = ist_dt.weekday() * 24 + ist_dt.hour
            tick_by_sname: dict[str, Mapping[str, Any]] = {}

            for ms_id, raw_metrics in tick.rows.items():
                desc = desc_by_id[ms_id]
                tick_by_sname[desc.source_name] = raw_metrics
                per_source_counts[desc.source_name] += 1

                prev_pair = prev_obs.get(ms_id)
                prev_ts_val, prev_row_val = prev_pair if prev_pair else (None, None)
                check_results, quality_flag = evaluate_row_checks(
                    tick.time, raw_metrics, prev_ts=prev_ts_val, prev_row=prev_row_val
                )
                prev_obs[ms_id] = (tick.time, raw_metrics)
                flag_counts[quality_flag] = flag_counts.get(quality_flag, 0) + 1

                for cr in check_results:
                    if cr.status in ("warn", "fail"):
                        key = f"{cr.check_name}:{cr.status}"
                        check_counts[key] = check_counts.get(key, 0) + 1
                        checks_buf.append(
                            (
                                tick.time,
                                ms_id,
                                cr.check_name,
                                cr.status,
                                cr.observed,
                                cr.threshold,
                                cr.detail,
                                run_id_str,
                            )
                        )

                # Expected & residual (NULL for DG_1 or missing baseline slot)
                expected_kw: float | None = None
                expected_basis: str | None = None
                residual_kw: float | None = None
                if desc.source_name not in BASELINE_EXCLUDED_SOURCES:
                    expected_kw = how_p50.get((ms_id, ist_slot))
                    win = baseline_windows.get(ms_id)
                    if expected_kw is not None and win is not None:
                        tick_date = tick.time.date()
                        expected_basis = (
                            "in_sample" if win[0] <= tick_date <= win[1] else "out_of_sample"
                        )
                        p_val = raw_metrics.get("real_power_kw")
                        if p_val is not None:
                            residual_kw = float(p_val) - expected_kw

                hist_row: dict[str, Any] = {
                    "time": tick.time,
                    "measurement_source_id": ms_id,
                    **{col: raw_metrics[col] for col in INTERVAL_METRIC_COLUMNS},
                    "expected_real_power_kw": expected_kw,
                    "expected_basis": expected_basis,
                    "residual_kw": residual_kw,
                    "data_quality_flag": quality_flag,
                    "sync_run_id": run_id_str,
                }
                history_buf.append(hist_row)
                contexts[ms_id].append(hist_row)

                st = state_map[ms_id]
                st["as_of_time"] = tick.time
                st["source_mode"] = adapter.mode
                for col in INTERVAL_METRIC_COLUMNS:
                    st[col] = raw_metrics[col]
                st["expected_real_power_kw"] = expected_kw
                st["expected_basis"] = expected_basis
                st["residual_kw"] = residual_kw
                st["staleness_sec"] = 0.0
                st["data_quality_flag"] = quality_flag
                st["source_status"] = "active"
                st["active_alarm_count"] = None
                st["sync_run_id"] = run_id_str
                st["updated_at"] = now_utc

                if tick_scorer is not None:
                    tick_scorer(ms_id, tick.time, contexts[ms_id], st)

            # Update staleness and source_ended for sources not present in this tick
            for ms_id, st in state_map.items():
                if ms_id in tick.rows:
                    continue
                last_ts = last_ts_by_id.get(ms_id)
                as_of = st.get("as_of_time")
                if last_ts is not None and tick.time > last_ts:
                    # Source dataset has ended (e.g. DG_1 after 2025-12-24 09:45 UTC).
                    # Not a fault: do not overwrite data_quality_flag with fail/gap.
                    st["source_status"] = "source_ended"
                if as_of is not None:
                    st["staleness_sec"] = max(0.0, (tick.time - as_of).total_seconds())
                st["sync_run_id"] = run_id_str
                st["updated_at"] = now_utc

            # Compute system-level energy balance hypotheses
            for eb in compute_energy_balance_for_tick(tick.time, tick_by_sname):
                balance_buf.append(
                    (
                        eb.time,
                        eb.hypothesis,
                        eb.main_vcb_kw,
                        eb.children_kw,
                        eb.residual_kw,
                        eb.residual_pct,
                        eb.children_present,
                        eb.children_expected,
                        run_id_str,
                    )
                )

            ticks_processed += 1
            if ticks_processed % effective_batch == 0:
                _flush_batch(final_status="running")

        _flush_batch(final_status="done", finished_at=datetime.now(timezone.utc))
        return SyncResult(
            sync_run_id=run_id_str,
            status="done",
            ticks_processed=ticks_processed,
            rows_replicated=rows_replicated,
            checks_flagged=checks_flagged,
            balance_rows=balance_rows_written,
            elapsed_sec=time_mod.monotonic() - t0,
        )
    except Exception as exc:
        conn.rollback()
        try:
            update_sync_run_progress(
                conn,
                run_uuid,
                rows_applied={
                    "ticks_processed": ticks_processed,
                    "rows_replicated": rows_replicated,
                    "checks_flagged": checks_flagged,
                    "balance_rows": balance_rows_written,
                },
                status="failed",
                finished_at=datetime.now(timezone.utc),
                error=str(exc),
            )
            conn.commit()
        except Exception:
            conn.rollback()
        raise
    finally:
        conn.close()
