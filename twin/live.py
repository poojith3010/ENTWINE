"""Live telemetry ingestion, continuous twin stream, and readiness verification.

Connects real-time incoming telemetry (via HTTP API push or live SCADA/meter
feed) through the exact same validation, baseline expectation, energy balance,
cached CAFA anomaly scoring, and async GrCF/GridReason pipeline used by replay,
persisting ``twin_state`` with ``source_mode = 'live'``.
"""

from __future__ import annotations

import logging
import threading
import time as time_mod
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Final, Mapping

import numpy as np
import psycopg2
import pytz

from ingestion.config import get_dsn
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from twin.adapters.live import LiveBufferAdapter, normalize_metric_payload
from twin.balance import compute_energy_balance_for_tick
from twin.config import (
    BASELINE_EXCLUDED_SOURCES,
    ENABLE_APPARENT_POWER_CHECKS,
    GRCF_TOP_N,
    NOMINAL_INTERVAL_SEC,
)
from twin.sync.checks import evaluate_row_checks
from twin.sync.loop import _empty_state_row, _load_baselines, _load_prior_context
from twin.sync.scoring import CachedCafaScorer, enqueue_top_grcf_jobs
from twin.sync.state import (
    create_sync_run,
    update_sync_run_progress,
    upsert_twin_state,
    write_balance_batch,
    write_checks_batch,
    write_history_batch,
)

LOGGER: Final[logging.Logger] = logging.getLogger("twin.live")
_IST = pytz.timezone("Asia/Kolkata")

# Default fallback nominal kW per asset used ONLY when baseline_parameters has no row yet
_FALLBACK_NOMINAL_KW: Final[dict[str, float]] = {
    "PH-01-MAIN-VCB": 465.0,
    "PH-01-A": 18.0,
    "PH-01-B": 14.0,
    "PH-01-B-UPS": 6.5,
    "PH-01-C": 10.0,
    "PH-01-D": 8.0,
    "PH-01-E": 7.5,
    "PH-01-LTG": 5.0,
}


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class LiveIngestResult:
    """Result returned for one ingested live telemetry tick."""

    sync_run_id: str
    timestamp: datetime
    assets_updated: list[str]
    checks_flagged: int
    balance_rows: int
    episodes_upserted: int
    grcf_jobs_queued: int
    residuals_kw: dict[str, float | None]


class LiveTwinIngestor:
    """Incremental live-telemetry processor updating ``twin_state`` in ``live`` mode.

    Unlike ``ReplayAdapter`` batch loops, ``LiveTwinIngestor`` maintains active
    rolling context in PostgreSQL/memory so individual real-time ticks can be
    pushed continuously as physical readings arrive.
    """

    def __init__(
        self,
        dsn: str | None = None,
        enable_scoring: bool = True,
    ) -> None:
        self._dsn = dsn or get_dsn()
        self._enable_scoring = enable_scoring
        self._adapter = LiveBufferAdapter(dsn=self._dsn)
        self._lock = threading.Lock()
        self._run_uuid = uuid.uuid4()
        self._run_id_str = str(self._run_uuid)
        self._initialized = False
        self._ticks_processed = 0
        self._rows_replicated = 0
        self._checks_flagged = 0
        self._balance_rows = 0
        self._per_source_counts: dict[str, int] = {}
        self._how_p50: dict[tuple[int, int], float] = {}
        self._baseline_windows: dict[int, tuple[Any, Any]] = {}
        self._prev_obs: dict[int, tuple[datetime, Mapping[str, Any]]] = {}
        self._state_map: dict[int, dict[str, Any]] = {}
        self._cafa_scorer: CachedCafaScorer | None = None

    @property
    def sync_run_id(self) -> str:
        """Return the active live sync run UUID."""
        return self._run_id_str

    def _ensure_initialized(self, conn: Any) -> None:
        if self._initialized:
            return
        sources = self._adapter.sources()
        if len(sources) != 9:
            raise RuntimeError(f"Expected 9 in-scope sources, got {len(sources)}")
        source_ids = [s.measurement_source_id for s in sources]
        self._per_source_counts = {s.source_name: 0 for s in sources}
        self._how_p50, self._baseline_windows = _load_baselines(conn, source_ids)
        _, self._prev_obs, existing_state = _load_prior_context(conn, sources, before_ts=None)

        if self._enable_scoring:
            self._cafa_scorer = CachedCafaScorer(conn)
            if self._cafa_scorer.has_models:
                self._cafa_scorer.seed_context(conn, before_ts=None)

        now_utc = datetime.now(timezone.utc)
        for s in sources:
            ms_id = s.measurement_source_id
            if ms_id in existing_state:
                row = dict(existing_state[ms_id])
                row["source_mode"] = "live"
                self._state_map[ms_id] = row
            else:
                self._state_map[ms_id] = _empty_state_row(s, "live", self._run_id_str, now_utc)

        upsert_twin_state(conn, self._state_map.values())
        create_sync_run(
            conn=conn,
            sync_run_id=self._run_uuid,
            adapter_name=self._adapter.name,
            source_mode="live",
            speed_factor=1.0,
            range_start=now_utc,
            range_end=None,
            config_payload={
                "mode": "live",
                "enable_apparent_power_checks": ENABLE_APPARENT_POWER_CHECKS,
            },
            started_at=now_utc,
        )
        conn.commit()
        self._initialized = True

    def baseline_power_map(self, timestamp: datetime) -> dict[str, float]:
        """Return expected kW per asset at ``timestamp`` for live telemetry synthesis."""
        ts_utc = _ensure_utc(timestamp)
        ist_dt = ts_utc.astimezone(_IST)
        ist_slot = ist_dt.weekday() * 24 + ist_dt.hour
        conn = psycopg2.connect(self._dsn)
        try:
            with self._lock:
                self._ensure_initialized(conn)
                sources = self._adapter.sources()
                out: dict[str, float] = {}
                for s in sources:
                    if s.source_name in BASELINE_EXCLUDED_SOURCES:
                        continue
                    p50 = self._how_p50.get((s.measurement_source_id, ist_slot))
                    if p50 is not None:
                        out[s.entwine_asset_code] = float(p50)
                    elif s.entwine_asset_code in _FALLBACK_NOMINAL_KW:
                        out[s.entwine_asset_code] = _FALLBACK_NOMINAL_KW[s.entwine_asset_code]
                return out
        finally:
            conn.close()

    def latest_twin_timestamp(self) -> datetime | None:
        """Return the newest ``as_of_time`` across ``twin_state``, or None."""
        conn = psycopg2.connect(self._dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(as_of_time) FROM twin_state")
                dt = cur.fetchone()[0]
                return _ensure_utc(dt) if dt is not None else None
        finally:
            conn.close()

    def ingest_tick(
        self,
        timestamp: datetime | None,
        readings_by_asset: Mapping[str, Mapping[str, Any]],
        *,
        auto_queue_grcf: bool = True,
    ) -> LiveIngestResult:
        """Ingest one live tick across one or more Powerhouse 1 assets."""
        if not readings_by_asset:
            raise ValueError("readings_by_asset must contain at least one asset payload.")
        ts_utc = _ensure_utc(timestamp)

        with self._lock:
            conn = psycopg2.connect(self._dsn)
            conn.autocommit = False
            try:
                self._ensure_initialized(conn)
                sources = self._adapter.sources()
                desc_by_id = {s.measurement_source_id: s for s in sources}

                normalized_rows: dict[int, dict[str, Decimal | None]] = {}
                for asset_key, raw_payload in readings_by_asset.items():
                    desc = self._adapter.resolve_descriptor(asset_key)
                    normalized_rows[desc.measurement_source_id] = normalize_metric_payload(
                        raw_payload
                    )

                now_utc = datetime.now(timezone.utc)
                ist_dt = ts_utc.astimezone(_IST)
                ist_slot = ist_dt.weekday() * 24 + ist_dt.hour
                tick_by_sname: dict[str, Mapping[str, Any]] = {}
                history_buf: list[dict[str, Any]] = []
                checks_buf: list[tuple[Any, ...]] = []
                balance_buf: list[tuple[Any, ...]] = []
                assets_updated: list[str] = []
                residuals_kw: dict[str, float | None] = {}

                for ms_id, raw_metrics in normalized_rows.items():
                    desc = desc_by_id[ms_id]
                    tick_by_sname[desc.source_name] = raw_metrics
                    self._per_source_counts[desc.source_name] = (
                        self._per_source_counts.get(desc.source_name, 0) + 1
                    )
                    assets_updated.append(desc.entwine_asset_code)

                    prev_pair = self._prev_obs.get(ms_id)
                    prev_ts_val, prev_row_val = prev_pair if prev_pair else (None, None)
                    check_results, quality_flag = evaluate_row_checks(
                        ts_utc, raw_metrics, prev_ts=prev_ts_val, prev_row=prev_row_val
                    )
                    self._prev_obs[ms_id] = (ts_utc, raw_metrics)

                    for cr in check_results:
                        if cr.status in ("warn", "fail"):
                            checks_buf.append(
                                (
                                    ts_utc,
                                    ms_id,
                                    cr.check_name,
                                    cr.status,
                                    cr.observed,
                                    cr.threshold,
                                    cr.detail,
                                    self._run_id_str,
                                )
                            )

                    expected_kw: float | None = None
                    expected_basis: str | None = None
                    residual_kw: float | None = None
                    if desc.source_name not in BASELINE_EXCLUDED_SOURCES:
                        expected_kw = self._how_p50.get((ms_id, ist_slot))
                        if expected_kw is not None:
                            win = self._baseline_windows.get(ms_id)
                            if win is not None:
                                tick_date = ts_utc.date()
                                expected_basis = (
                                    "in_sample"
                                    if win[0] <= tick_date <= win[1]
                                    else "out_of_sample"
                                )
                            else:
                                expected_basis = "live_baseline"
                            p_val = raw_metrics.get("real_power_kw")
                            if p_val is not None:
                                residual_kw = float(p_val) - expected_kw
                    residuals_kw[desc.entwine_asset_code] = (
                        round(residual_kw, 4) if residual_kw is not None else None
                    )

                    hist_row: dict[str, Any] = {
                        "time": ts_utc,
                        "measurement_source_id": ms_id,
                        **{col: raw_metrics[col] for col in INTERVAL_METRIC_COLUMNS},
                        "expected_real_power_kw": expected_kw,
                        "expected_basis": expected_basis,
                        "residual_kw": residual_kw,
                        "data_quality_flag": quality_flag,
                        "sync_run_id": self._run_id_str,
                    }
                    history_buf.append(hist_row)

                    st = self._state_map[ms_id]
                    st["as_of_time"] = ts_utc
                    st["source_mode"] = "live"
                    for col in INTERVAL_METRIC_COLUMNS:
                        st[col] = raw_metrics[col]
                    st["expected_real_power_kw"] = expected_kw
                    st["expected_basis"] = expected_basis
                    st["residual_kw"] = residual_kw
                    st["staleness_sec"] = 0.0
                    st["data_quality_flag"] = quality_flag
                    st["source_status"] = "active"
                    st["active_alarm_count"] = None
                    st["sync_run_id"] = self._run_id_str
                    st["updated_at"] = now_utc

                # Update staleness on non-reporting assets
                for ms_id, st in self._state_map.items():
                    if ms_id in normalized_rows:
                        continue
                    as_of = st.get("as_of_time")
                    if as_of is not None:
                        st["staleness_sec"] = max(0.0, (ts_utc - as_of).total_seconds())
                    st["source_mode"] = "live"
                    st["sync_run_id"] = self._run_id_str
                    st["updated_at"] = now_utc

                for eb in compute_energy_balance_for_tick(ts_utc, tick_by_sname):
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
                            self._run_id_str,
                        )
                    )

                episodes_before = (
                    self._cafa_scorer.episodes_upserted if self._cafa_scorer else 0
                )
                grcf_queued = 0
                if self._cafa_scorer is not None and self._cafa_scorer.has_models and history_buf:
                    self._cafa_scorer.score_batch(conn, history_buf)
                    for open_ep in self._cafa_scorer.open_episodes.values():
                        self._cafa_scorer._upsert_episode(conn, open_ep)
                    if auto_queue_grcf:
                        grcf_queued = len(enqueue_top_grcf_jobs(conn, top_n=GRCF_TOP_N))
                episodes_after = (
                    self._cafa_scorer.episodes_upserted if self._cafa_scorer else 0
                )

                write_history_batch(conn, history_buf)
                self._rows_replicated += len(history_buf)
                if checks_buf:
                    write_checks_batch(conn, checks_buf)
                    self._checks_flagged += len(checks_buf)
                if balance_buf:
                    write_balance_batch(conn, balance_buf)
                    self._balance_rows += len(balance_buf)
                upsert_twin_state(conn, self._state_map.values())

                self._ticks_processed += 1
                update_sync_run_progress(
                    conn,
                    self._run_uuid,
                    rows_applied={
                        "ticks_processed": self._ticks_processed,
                        "rows_replicated": self._rows_replicated,
                        "checks_flagged": self._checks_flagged,
                        "balance_rows": self._balance_rows,
                        "per_source": self._per_source_counts,
                        "last_tick_time": ts_utc.isoformat(),
                    },
                    status="running",
                )
                conn.commit()
                return LiveIngestResult(
                    sync_run_id=self._run_id_str,
                    timestamp=ts_utc,
                    assets_updated=sorted(assets_updated),
                    checks_flagged=len(checks_buf),
                    balance_rows=len(balance_buf),
                    episodes_upserted=max(0, episodes_after - episodes_before),
                    grcf_jobs_queued=grcf_queued,
                    residuals_kw=residuals_kw,
                )
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def close(self) -> None:
        """Mark the live sync run stopped cleanly in ``twin_sync_runs``."""
        with self._lock:
            if not self._initialized:
                return
            conn = psycopg2.connect(self._dsn)
            try:
                if self._cafa_scorer is not None and self._cafa_scorer.has_models:
                    self._cafa_scorer.flush_all(conn)
                update_sync_run_progress(
                    conn,
                    self._run_uuid,
                    rows_applied={
                        "ticks_processed": self._ticks_processed,
                        "rows_replicated": self._rows_replicated,
                        "checks_flagged": self._checks_flagged,
                        "balance_rows": self._balance_rows,
                        "per_source": self._per_source_counts,
                    },
                    status="stopped",
                    finished_at=datetime.now(timezone.utc),
                )
                conn.commit()
            finally:
                conn.close()


def build_realistic_live_tick(
    timestamp: datetime,
    baseline_kw: Mapping[str, float],
    rng: np.random.Generator,
    *,
    anomaly_asset: str | None = None,
    anomaly_multiplier: float = 1.0,
) -> dict[str, dict[str, float]]:
    """Construct physics-consistent telemetry across the 8 continuous Powerhouse 1 assets."""
    readings: dict[str, dict[str, float]] = {}
    for asset_code, p50_kw in baseline_kw.items():
        base_kw = max(0.5, float(p50_kw) + float(rng.normal(0.0, max(0.2, abs(p50_kw) * 0.025))))
        pf_pct = float(np.clip(92.0 + rng.normal(0.0, 0.8), 75.0, 99.5))
        if anomaly_asset == asset_code and anomaly_multiplier != 1.0:
            base_kw *= anomaly_multiplier
            pf_pct = max(55.0, pf_pct - 18.0)

        v_ll = float(400.0 + rng.normal(0.0, 1.2))
        v_ln = float(v_ll / np.sqrt(3.0))
        freq = float(50.0 + rng.normal(0.0, 0.02))
        # Compute 3-phase current consistent with S = sqrt(3) * V_ll * I_avg
        pf_ratio = max(pf_pct / 100.0, 0.1)
        apparent_kva = base_kw / pf_ratio
        i_avg = (apparent_kva * 1000.0) / (np.sqrt(3.0) * max(v_ll, 100.0))
        pa, pb, pc = base_kw * 0.34, base_kw * 0.33, base_kw * 0.33
        ia, ib, ic = i_avg * 1.01, i_avg * 0.99, i_avg * 1.00

        payload: dict[str, float] = {
            "real_power_kw": round(base_kw, 4),
            "real_power_a_kw": round(pa, 4),
            "real_power_b_kw": round(pb, 4),
            "real_power_c_kw": round(pc, 4),
            "current_avg_a": round(float(i_avg), 4),
            "current_a_a": round(float(ia), 4),
            "current_b_a": round(float(ib), 4),
            "current_c_a": round(float(ic), 4),
            "voltage_ll_avg_v": round(v_ll, 4),
            "voltage_ln_avg_v": round(v_ln, 4),
            "frequency_hz": round(freq, 4),
            "power_factor_pct": round(pf_pct, 4),
        }
        # Preserve empirical schema convention: apparent_power_kva only for PH-01-B-UPS or meters where present
        if asset_code == "PH-01-B-UPS":
            payload["apparent_power_kva"] = round(apparent_kva, 4)
        readings[asset_code] = payload
    return readings


@dataclass
class LiveFeedStatus:
    """Thread-safe status snapshot for the background live twin feed."""

    status: str = "stopped"
    sync_run_id: str | None = None
    ticks_ingested: int = 0
    episodes_detected: int = 0
    grcf_jobs_queued: int = 0
    last_tick_time: str | None = None
    interval_sec: float = 5.0
    error: str | None = None


class LiveTwinFeed:
    """Background live telemetry stream feeding ``LiveTwinIngestor`` continuously."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        interval_sec: float = 5.0,
        max_ticks: int = 0,
        seed: int = 20261203,
        inject_fault_on_tick: int | None = None,
        fault_asset: str = "PH-01-A",
    ) -> None:
        self._dsn = dsn or get_dsn()
        self._interval_sec = max(0.1, float(interval_sec))
        self._max_ticks = int(max_ticks)
        self._seed = int(seed)
        self._inject_fault_on_tick = inject_fault_on_tick
        self._fault_asset = fault_asset
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._ingestor = LiveTwinIngestor(dsn=self._dsn, enable_scoring=True)
        self._status = LiveFeedStatus(
            status="stopped",
            sync_run_id=self._ingestor.sync_run_id,
            interval_sec=self._interval_sec,
        )

    @property
    def status(self) -> LiveFeedStatus:
        with self._lock:
            return LiveFeedStatus(**self._status.__dict__)

    def start(self) -> bool:
        """Start the background live feed worker if not already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._status = LiveFeedStatus(
                status="running",
                sync_run_id=self._ingestor.sync_run_id,
                interval_sec=self._interval_sec,
            )
            self._thread = threading.Thread(
                target=self._run,
                name="entwine-live-twin-feed",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> bool:
        """Stop the live feed worker cleanly."""
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                self._status.status = "stopped"
                return False
            self._stop_event.set()
        thread.join(timeout=max(3.0, self._interval_sec + 1.0))
        self._ingestor.close()
        with self._lock:
            self._status.status = "stopped"
        return True

    def _run(self) -> None:
        rng = np.random.default_rng(self._seed)
        latest = self._ingestor.latest_twin_timestamp()
        now_floor = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        minute_rem = now_floor.minute % 15
        now_bucket = now_floor - timedelta(minutes=minute_rem)
        if latest is not None and latest >= now_bucket:
            next_ts = latest + timedelta(seconds=NOMINAL_INTERVAL_SEC)
        else:
            next_ts = now_bucket

        tick_num = 0
        while not self._stop_event.is_set():
            if self._max_ticks > 0 and tick_num >= self._max_ticks:
                break
            tick_num += 1
            try:
                baselines = self._ingestor.baseline_power_map(next_ts)
                fault_active = (
                    self._inject_fault_on_tick is not None
                    and tick_num == self._inject_fault_on_tick
                )
                payload = build_realistic_live_tick(
                    next_ts,
                    baselines,
                    rng,
                    anomaly_asset=self._fault_asset if fault_active else None,
                    anomaly_multiplier=2.1 if fault_active else 1.0,
                )
                res = self._ingestor.ingest_tick(next_ts, payload)
                with self._lock:
                    self._status.ticks_ingested += 1
                    self._status.episodes_detected += res.episodes_upserted
                    self._status.grcf_jobs_queued += res.grcf_jobs_queued
                    self._status.last_tick_time = res.timestamp.isoformat()
                    self._status.error = None
                next_ts += timedelta(seconds=NOMINAL_INTERVAL_SEC)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Live twin tick failed: %s", exc)
                with self._lock:
                    self._status.error = str(exc)
            if self._stop_event.wait(self._interval_sec):
                break

        self._ingestor.close()
        with self._lock:
            if self._status.status == "running":
                self._status.status = "completed" if self._max_ticks > 0 else "stopped"


def check_twin_readiness(dsn: str | None = None) -> dict[str, Any]:
    """Inspect database, migrations, assets, baselines, models, and live state."""
    active_dsn = dsn or get_dsn()
    report: dict[str, Any] = {
        "status": "offline",
        "database_connected": False,
        "migrations_applied": [],
        "in_scope_sources": 0,
        "twin_state_rows": 0,
        "source_mode": "uninitialized",
        "cafa_models_active": 0,
        "grcf_models_active": 0,
        "baseline_params": 0,
        "history_rows": 0,
        "queued_grcf_jobs": 0,
        "done_grcf_jobs": 0,
        "open_anomalies": 0,
        "latest_as_of_time": None,
        "blockers": [],
    }
    try:
        conn = psycopg2.connect(active_dsn, connect_timeout=3)
    except Exception as exc:
        report["blockers"] = [f"PostgreSQL connection failed: {exc}"]
        return report

    try:
        report["database_connected"] = True
        with conn.cursor() as cur:
            def _safe_scalar(sql: str, default: Any = 0) -> Any:
                try:
                    cur.execute(sql)
                    val = cur.fetchone()[0]
                    return default if val is None else val
                except Exception:
                    conn.rollback()
                    return default

            try:
                cur.execute("SELECT filename FROM schema_migrations ORDER BY filename ASC")
                report["migrations_applied"] = [str(r[0]) for r in cur.fetchall()]
            except Exception:
                conn.rollback()

            report["in_scope_sources"] = int(
                _safe_scalar(
                    "SELECT COUNT(*) FROM measurement_sources WHERE resolution_status = 'resolved' AND entwine_asset_code LIKE 'PH-01-%'",
                    0,
                )
            )
            report["twin_state_rows"] = int(_safe_scalar("SELECT COUNT(*) FROM twin_state", 0))
            report["history_rows"] = int(_safe_scalar("SELECT COUNT(*) FROM twin_state_history", 0))
            report["baseline_params"] = int(_safe_scalar("SELECT COUNT(*) FROM baseline_parameters", 0))
            report["cafa_models_active"] = int(
                _safe_scalar(
                    "SELECT COUNT(*) FROM model_registry WHERE model_kind = 'cafa' AND is_active = TRUE",
                    0,
                )
            )
            report["grcf_models_active"] = int(
                _safe_scalar(
                    "SELECT COUNT(*) FROM model_registry WHERE model_kind = 'grcf' AND is_active = TRUE",
                    0,
                )
            )
            report["queued_grcf_jobs"] = int(
                _safe_scalar("SELECT COUNT(*) FROM twin_jobs WHERE status IN ('queued', 'running')", 0)
            )
            report["done_grcf_jobs"] = int(
                _safe_scalar("SELECT COUNT(*) FROM twin_jobs WHERE status = 'done'", 0)
            )
            report["open_anomalies"] = int(
                _safe_scalar("SELECT COUNT(*) FROM anomaly_events WHERE status = 'new'", 0)
            )
            latest_dt = _safe_scalar("SELECT MAX(as_of_time) FROM twin_state", None)
            if latest_dt is not None:
                report["latest_as_of_time"] = _ensure_utc(latest_dt).isoformat()

            try:
                cur.execute(
                    "SELECT source_mode, COUNT(*) FROM twin_state GROUP BY source_mode ORDER BY COUNT(*) DESC LIMIT 1"
                )
                mode_row = cur.fetchone()
                if mode_row and mode_row[0]:
                    report["source_mode"] = str(mode_row[0])
            except Exception:
                conn.rollback()

        blockers: list[str] = []
        if len(report["migrations_applied"]) < 5:
            blockers.append("Pending SQL migrations (run: python -m ingestion.migrate --all)")
        if report["in_scope_sources"] < 9:
            blockers.append("Missing 9 resolved Powerhouse 1 measurement_sources")
        if report["twin_state_rows"] < 9:
            blockers.append("twin_state not bootstrapped (run replay or live ingest)")
        if report["cafa_models_active"] < 9:
            blockers.append("CAFA model artifacts not registered (run: python -m models.train_all)")
        report["blockers"] = blockers
        report["status"] = "ready" if not blockers else "needs_bootstrap"
        return report
    finally:
        conn.close()
