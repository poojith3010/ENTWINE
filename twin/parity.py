"""Replication contract checker (R1-R7) for the ENTWINE digital twin."""

from __future__ import annotations

import argparse
import hashlib
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg2

from ingestion.config import DATA_DIR, get_dsn
from ingestion.discover import discover_sources
from ingestion.readers.measurement_csv import read_measurement_csv
from ingestion.readers.tabular_xls import read_tabular_xls
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from registry.resolve import IN_SCOPE_SOURCE_NAMES, OUT_OF_SCOPE_SOURCES

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_REPORT = _PROJECT_ROOT / "docs" / "twin" / "REPLICATION_REPORT.md"


@dataclass(frozen=True)
class SourceParityRow:
    """Parity check results for one of the nine in-scope sources."""

    source_name: str
    measurement_source_id: int
    source_count: int
    twin_count: int
    r1_row_parity: bool
    r2_timestamp_parity: bool
    r3_value_parity: bool
    r4_latest_state_parity: bool
    r6_content_hash: str
    r7_spot_checked: int
    r7_spot_passed: bool


@dataclass(frozen=True)
class ParityReport:
    """Full R1-R7 parity report."""

    rows: list[SourceParityRow]
    r5_scope_parity: bool
    twin_state_count: int
    out_of_scope_history_count: int
    all_passed: bool
    report_path: Path | None = None


def compute_source_content_hashes(dsn: str | None = None) -> dict[str, str]:
    """Compute deterministic SHA-256 hash over ordered metrics per source (R6)."""
    dsn = dsn or get_dsn()
    cols_sql = ", ".join(INTERVAL_METRIC_COLUMNS)
    conn = psycopg2.connect(dsn)
    hashes: dict[str, str] = {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT measurement_source_id, source_name
                FROM measurement_sources
                WHERE source_name = ANY(%s)
                ORDER BY measurement_source_id
                """,
                (list(IN_SCOPE_SOURCE_NAMES),),
            )
            sources = cur.fetchall()

        for ms_id, sname in sources:
            h = hashlib.sha256()
            with conn.cursor(name=f"hash_cur_{ms_id}") as cur:
                cur.itersize = 5000
                cur.execute(
                    f"""
                    SELECT time, {cols_sql}
                    FROM twin_state_history
                    WHERE measurement_source_id = %s
                    ORDER BY time ASC
                    """,
                    (ms_id,),
                )
                for row in cur:
                    parts = [row[0].astimezone(timezone.utc).isoformat()]
                    for val in row[1:]:
                        parts.append("NULL" if val is None else str(val))
                    h.update(("|".join(parts) + "\n").encode("utf-8"))
            hashes[str(sname)] = h.hexdigest()
    finally:
        conn.close()
    return hashes


def _load_raw_records_by_source(dsn: str) -> dict[str, dict[datetime, dict[str, Any]]]:
    """Re-parse raw XLS/CSV files through existing ingestion readers for R7."""
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT source_name, measurement_source_id, entwine_asset_code "
                "FROM measurement_sources"
            )
            source_map = {
                sname: {
                    "measurement_source_id": ms_id,
                    "entwine_asset_code": code,
                    "confidence": "strong_inference",
                }
                for sname, ms_id, code in cur.fetchall()
            }
    finally:
        conn.close()

    raw_by_source: dict[str, dict[datetime, dict[str, Any]]] = {
        s: {} for s in IN_SCOPE_SOURCE_NAMES
    }

    for sf in discover_sources():
        fpath = Path(sf.file_path)
        if not fpath.is_absolute():
            fpath = DATA_DIR.parent / fpath
        if sf.source_category == "interval_telemetry" and sf.source_name in raw_by_source:
            sinfo = source_map[sf.source_name]
            for rec in read_tabular_xls(
                fpath,
                sf.source_name,
                0,
                sinfo["measurement_source_id"],
                sinfo["entwine_asset_code"],
            ):
                if rec.get("__rejected__"):
                    continue
                raw_by_source[sf.source_name][rec["ts"]] = rec
        elif sf.source_category == "measurement_csv":
            for rec in read_measurement_csv(fpath, 0, source_map):
                if rec.get("__rejected__"):
                    continue
                sname = rec["source_name"]
                if sname in raw_by_source:
                    raw_by_source[sname][rec["ts"]] = rec
    return raw_by_source


def verify_parity(
    dsn: str | None = None,
    output_path: Path | None = _DEFAULT_REPORT,
    spot_sample_size: int = 1000,
    seed: int = 42,
    run_r7_raw_spot_check: bool = True,
) -> ParityReport:
    """Verify R1-R7 across all nine sources and write ``REPLICATION_REPORT.md``."""
    dsn = dsn or get_dsn()
    hashes = compute_source_content_hashes(dsn)
    raw_by_source = _load_raw_records_by_source(dsn) if run_r7_raw_spot_check else {}

    conn = psycopg2.connect(dsn)
    parity_rows: list[SourceParityRow] = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT measurement_source_id, source_name
                FROM measurement_sources
                WHERE source_name = ANY(%s)
                ORDER BY measurement_source_id
                """,
                (list(IN_SCOPE_SOURCE_NAMES),),
            )
            sources = cur.fetchall()

            # R5 — Scope parity
            cur.execute("SELECT COUNT(*) FROM twin_state")
            twin_state_count = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT COUNT(*) FROM twin_state ts
                JOIN measurement_sources ms ON ms.measurement_source_id = ts.measurement_source_id
                WHERE ms.source_name = ANY(%s)
                """,
                (list(OUT_OF_SCOPE_SOURCES),),
            )
            oos_state = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT COUNT(*) FROM twin_state_history tsh
                JOIN measurement_sources ms ON ms.measurement_source_id = tsh.measurement_source_id
                WHERE ms.source_name = ANY(%s)
                """,
                (list(OUT_OF_SCOPE_SOURCES),),
            )
            oos_hist = int(cur.fetchone()[0])
            r5_ok = (twin_state_count == 9) and (oos_state == 0) and (oos_hist == 0)

            distinct_checks = " OR ".join(
                f"(it.{c} IS DISTINCT FROM tsh.{c})" for c in INTERVAL_METRIC_COLUMNS
            )
            state_distinct = " OR ".join(
                f"(ts.{c} IS DISTINCT FROM tsh.{c})" for c in INTERVAL_METRIC_COLUMNS
            )

            rng = random.Random(seed)
            for ms_id, sname in sources:
                cur.execute(
                    "SELECT COUNT(*) FROM interval_telemetry WHERE measurement_source_id = %s",
                    (ms_id,),
                )
                src_count = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT COUNT(*) FROM twin_state_history WHERE measurement_source_id = %s",
                    (ms_id,),
                )
                twin_count = int(cur.fetchone()[0])
                r1_ok = src_count == twin_count

                # R2 — Timestamp parity
                cur.execute(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT ts FROM interval_telemetry WHERE measurement_source_id = %s
                        EXCEPT
                        SELECT time FROM twin_state_history WHERE measurement_source_id = %s
                    ) a
                    """,
                    (ms_id, ms_id),
                )
                missing_ts = int(cur.fetchone()[0])
                cur.execute(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT time FROM twin_state_history WHERE measurement_source_id = %s
                        EXCEPT
                        SELECT ts FROM interval_telemetry WHERE measurement_source_id = %s
                    ) b
                    """,
                    (ms_id, ms_id),
                )
                extra_ts = int(cur.fetchone()[0])
                r2_ok = (missing_ts == 0) and (extra_ts == 0)

                # R3 — Value parity (all 17 columns IS NOT DISTINCT FROM)
                cur.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM interval_telemetry it
                    FULL OUTER JOIN twin_state_history tsh
                      ON tsh.time = it.ts
                     AND tsh.measurement_source_id = it.measurement_source_id
                    WHERE (it.measurement_source_id = %s OR tsh.measurement_source_id = %s)
                      AND (
                          it.ts IS NULL OR tsh.time IS NULL
                          OR {distinct_checks}
                      )
                    """,
                    (ms_id, ms_id),
                )
                mismatched_rows = int(cur.fetchone()[0])
                r3_ok = mismatched_rows == 0

                # R4 — Latest-state parity
                cur.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM twin_state ts
                    JOIN (
                        SELECT *
                        FROM twin_state_history
                        WHERE measurement_source_id = %s
                        ORDER BY time DESC
                        LIMIT 1
                    ) tsh ON tsh.measurement_source_id = ts.measurement_source_id
                    WHERE ts.measurement_source_id = %s
                      AND ts.as_of_time = tsh.time
                      AND NOT ({state_distinct})
                    """,
                    (ms_id, ms_id),
                )
                r4_ok = int(cur.fetchone()[0]) == 1

                # R7 — Raw spot check
                r7_checked = 0
                r7_ok = True
                if run_r7_raw_spot_check:
                    raw_map = raw_by_source.get(sname, {})
                    raw_timestamps = sorted(raw_map.keys())
                    sample_n = min(spot_sample_size, len(raw_timestamps))
                    sampled_ts = rng.sample(raw_timestamps, sample_n)
                    cols_sql = ", ".join(INTERVAL_METRIC_COLUMNS)
                    cur.execute(
                        f"""
                        SELECT time, {cols_sql}
                        FROM twin_state_history
                        WHERE measurement_source_id = %s
                          AND time = ANY(%s)
                        """,
                        (ms_id, sampled_ts),
                    )
                    twin_sampled = {row[0]: row[1:] for row in cur.fetchall()}
                    for ts_val in sampled_ts:
                        if ts_val not in twin_sampled:
                            r7_ok = False
                            break
                        raw_rec = raw_map[ts_val]
                        twin_vals = twin_sampled[ts_val]
                        for idx, col in enumerate(INTERVAL_METRIC_COLUMNS):
                            rv = raw_rec.get(col)
                            tv = twin_vals[idx]
                            if rv is None and tv is None:
                                continue
                            if (rv is None) != (tv is None):
                                r7_ok = False
                                break
                            # interval_telemetry stores NUMERIC(*,4)
                            if abs(float(rv) - float(tv)) > 1e-4 + 1e-9:
                                r7_ok = False
                                break
                        if not r7_ok:
                            break
                        r7_checked += 1

                parity_rows.append(
                    SourceParityRow(
                        source_name=str(sname),
                        measurement_source_id=int(ms_id),
                        source_count=src_count,
                        twin_count=twin_count,
                        r1_row_parity=r1_ok,
                        r2_timestamp_parity=r2_ok,
                        r3_value_parity=r3_ok,
                        r4_latest_state_parity=r4_ok,
                        r6_content_hash=hashes.get(str(sname), ""),
                        r7_spot_checked=r7_checked,
                        r7_spot_passed=r7_ok,
                    )
                )
    finally:
        conn.close()

    all_passed = r5_ok and all(
        r.r1_row_parity
        and r.r2_timestamp_parity
        and r.r3_value_parity
        and r.r4_latest_state_parity
        and r.r7_spot_passed
        for r in parity_rows
    )

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# ENTWINE Digital Twin — Replication Contract Report (R1–R7)",
            "",
            f"_Generated: {datetime.now(timezone.utc).isoformat()}_",
            "",
            f"**Overall Status:** `{'PASS' if all_passed else 'FAIL'}`",
            "",
            "## Scope Parity (R5)",
            "",
            f"- `twin_state` row count: **{twin_state_count}** (expected `9`): `{'PASS' if twin_state_count == 9 else 'FAIL'}`",
            f"- Out-of-scope / quarantined rows in `twin_state`: **{oos_state}** (`{'PASS' if oos_state == 0 else 'FAIL'}`)",
            f"- Out-of-scope / quarantined rows in `twin_state_history`: **{oos_hist}** (`{'PASS' if oos_hist == 0 else 'FAIL'}`)",
            "",
            "## Per-Source Parity (R1–R4, R6–R7)",
            "",
            "| Source Name | `ms_id` | Source Rows | Twin Rows | R1 (Count) | R2 (Time) | R3 (Values) | R4 (Latest) | R6 Hash (prefix) | R7 Spot (`n`, seed=42) |",
            "|---|---:|---:|---:|:---:|:---:|:---:|:---:|---|---|",
        ]
        for r in parity_rows:
            r7_lbl = f"{'PASS' if r.r7_spot_passed else 'FAIL'} ({r.r7_spot_checked})"
            lines.append(
                f"| `{r.source_name}` | {r.measurement_source_id} | {r.source_count} | {r.twin_count} | "
                f"{'PASS' if r.r1_row_parity else 'FAIL'} | "
                f"{'PASS' if r.r2_timestamp_parity else 'FAIL'} | "
                f"{'PASS' if r.r3_value_parity else 'FAIL'} | "
                f"{'PASS' if r.r4_latest_state_parity else 'FAIL'} | "
                f"`{r.r6_content_hash[:12]}` | {r7_lbl} |"
            )
        lines.append("")
        output_path.write_text("\n".join(lines), encoding="utf-8")

    return ParityReport(
        rows=parity_rows,
        r5_scope_parity=r5_ok,
        twin_state_count=twin_state_count,
        out_of_scope_history_count=oos_hist,
        all_passed=all_passed,
        report_path=output_path,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify ENTWINE replication parity (R1-R7).")
    parser.add_argument("--output", type=Path, default=_DEFAULT_REPORT)
    parser.add_argument("--skip-r7", action="store_true")
    args = parser.parse_args()

    report = verify_parity(output_path=args.output, run_r7_raw_spot_check=not args.skip_r7)
    for r in report.rows:
        print(
            f"{r.source_name:26s} rows={r.twin_count}/{r.source_count} "
            f"R1={r.r1_row_parity} R2={r.r2_timestamp_parity} "
            f"R3={r.r3_value_parity} R4={r.r4_latest_state_parity} "
            f"R7={r.r7_spot_passed}({r.r7_spot_checked}) hash={r.r6_content_hash[:12]}"
        )
    print(f"R5 scope parity={report.r5_scope_parity} | OVERALL={'PASS' if report.all_passed else 'FAIL'}")
    print(f"Report written to: {report.report_path}")
    return 0 if report.all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
