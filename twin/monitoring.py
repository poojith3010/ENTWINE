"""Operational monitoring metrics for the Powerhouse 1 Digital Twin."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Final

import psycopg2

from ingestion.config import get_dsn
from twin.config import GAP_FAIL_SEC, NOMINAL_INTERVAL_SEC

STALE_SLA_SEC: Final[float] = float(GAP_FAIL_SEC)  # 3600s (> 1 hour behind latest twin tick)


def compute_operational_monitoring(dsn: str | None = None) -> dict[str, Any]:
    """Summarize live operational health across twin state, checks, jobs, and sync runs."""
    active_dsn = dsn or get_dsn()
    now_utc = datetime.now(timezone.utc)
    report: dict[str, Any] = {
        "timestamp": now_utc.isoformat(),
        "overall_health": "offline",
        "database_connected": False,
        "assets_total": 0,
        "assets_active": 0,
        "assets_stale": 0,
        "assets_source_ended": 0,
        "quality_flags": {},
        "max_staleness_sec": None,
        "recent_checks_warn": 0,
        "recent_checks_fail": 0,
        "jobs_queued": 0,
        "jobs_running": 0,
        "jobs_done": 0,
        "jobs_failed": 0,
        "anomalies_new": 0,
        "anomalies_acknowledged": 0,
        "anomalies_resolved": 0,
        "latest_sync_run": None,
        "per_asset_health": [],
        "alerts": [],
    }
    try:
        conn = psycopg2.connect(active_dsn, connect_timeout=3)
    except Exception as exc:
        report["alerts"] = [f"Database unreachable: {exc}"]
        return report

    try:
        report["database_connected"] = True
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ms.entwine_asset_code, ts.source_mode, ts.source_status,
                       ts.data_quality_flag, ts.as_of_time, ts.staleness_sec,
                       ts.real_power_kw, ts.residual_kw, ts.updated_at
                FROM twin_state ts
                JOIN measurement_sources ms
                  ON ms.measurement_source_id = ts.measurement_source_id
                ORDER BY ts.measurement_source_id ASC
                """
            )
            state_rows = cur.fetchall()

            per_asset: list[dict[str, Any]] = []
            max_stale: float | None = None
            qflags: dict[str, int] = {}
            alerts: list[str] = []

            for (
                asset_code,
                source_mode,
                source_status,
                dq_flag,
                as_of_time,
                staleness_sec,
                real_power_kw,
                residual_kw,
                updated_at,
            ) in state_rows:
                report["assets_total"] += 1
                stale_val = float(staleness_sec) if staleness_sec is not None else None
                if stale_val is not None:
                    max_stale = stale_val if max_stale is None else max(max_stale, stale_val)

                flag_key = str(dq_flag or "unknown")
                qflags[flag_key] = qflags.get(flag_key, 0) + 1

                if source_status == "source_ended":
                    report["assets_source_ended"] += 1
                elif stale_val is not None and stale_val > STALE_SLA_SEC:
                    report["assets_stale"] += 1
                    alerts.append(f"{asset_code}: staleness {stale_val:.0f}s exceeds {STALE_SLA_SEC:.0f}s SLA")
                elif source_status == "active":
                    report["assets_active"] += 1

                if dq_flag == "fail":
                    alerts.append(f"{asset_code}: latest data_quality_flag='fail'")

                per_asset.append(
                    {
                        "asset_code": asset_code,
                        "source_mode": source_mode,
                        "source_status": source_status,
                        "data_quality_flag": dq_flag,
                        "as_of_time": as_of_time.isoformat() if as_of_time else None,
                        "staleness_sec": stale_val,
                        "real_power_kw": float(real_power_kw) if real_power_kw is not None else None,
                        "residual_kw": float(residual_kw) if residual_kw is not None else None,
                        "updated_at": updated_at.isoformat() if updated_at else None,
                    }
                )

            report["per_asset_health"] = per_asset
            report["max_staleness_sec"] = max_stale
            report["quality_flags"] = qflags

            cur.execute(
                """
                SELECT status, COUNT(*)
                FROM (
                    SELECT status FROM twin_checks ORDER BY time DESC LIMIT 500
                ) recent
                GROUP BY status
                """
            )
            for chk_status, cnt in cur.fetchall():
                if chk_status == "warn":
                    report["recent_checks_warn"] = int(cnt)
                elif chk_status == "fail":
                    report["recent_checks_fail"] = int(cnt)

            cur.execute("SELECT status, COUNT(*) FROM twin_jobs GROUP BY status")
            for j_status, cnt in cur.fetchall():
                key = f"jobs_{j_status}"
                if key in report:
                    report[key] = int(cnt)

            if report["jobs_failed"] > 0:
                alerts.append(f"{report['jobs_failed']} failed GrCF job(s) in twin_jobs")

            cur.execute("SELECT status, COUNT(*) FROM anomaly_events GROUP BY status")
            for a_status, cnt in cur.fetchall():
                key = f"anomalies_{a_status}"
                if key in report:
                    report[key] = int(cnt)

            cur.execute(
                """
                SELECT sync_run_id, adapter, source_mode, status, rows_applied,
                       started_at, finished_at, error
                FROM twin_sync_runs
                ORDER BY started_at DESC NULLS LAST
                LIMIT 1
                """
            )
            sr = cur.fetchone()
            if sr:
                report["latest_sync_run"] = {
                    "sync_run_id": str(sr[0]),
                    "adapter": sr[1],
                    "source_mode": sr[2],
                    "status": sr[3],
                    "rows_applied": sr[4],
                    "started_at": sr[5].isoformat() if sr[5] else None,
                    "finished_at": sr[6].isoformat() if sr[6] else None,
                    "error": sr[7],
                }
                if sr[3] == "failed":
                    alerts.append(f"Latest sync run failed: {sr[7]}")

            report["alerts"] = alerts
            if report["assets_total"] == 0:
                report["overall_health"] = "uninitialized"
            elif alerts:
                report["overall_health"] = "degraded"
            else:
                report["overall_health"] = "healthy"
            return report
    finally:
        conn.close()
