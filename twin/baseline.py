"""Derive historical hour-of-week and power-factor baselines from interval_telemetry.

Baselines are computed strictly from the chronologically first 80% of each
in-scope source's data (excluding ``POWERHOUSE_1.DG_1``, an intermittent backup
generator whose expected power is kept NULL).  Slots with fewer than
``BASELINE_MIN_OBS_PER_SLOT`` observations are skipped rather than filled.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date
from typing import Final

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.twin_data_connector import get_database_engine
from registry.resolve import IN_SCOPE_SOURCE_NAMES
from twin.config import (
    BASELINE_EXCLUDED_SOURCES,
    BASELINE_MIN_OBS_PER_SLOT,
    BASELINE_SOURCE_TAG,
    BASELINE_TRAIN_FRAC,
)

LOGGER: Final[logging.Logger] = logging.getLogger("twin.baseline")


@dataclass(frozen=True)
class SourceBaselineSummary:
    """Audit summary for one source's baseline derivation."""

    source_name: str
    measurement_source_id: int
    total_rows: int
    train_rows: int
    valid_from: date | None
    valid_to: date | None
    slots_written: int
    slots_skipped: int
    skip_reasons: dict[int, str]
    pf_params_written: int
    content_hash: str
    status: str  # 'derived' | 'excluded' | 'insufficient_data'


def _compute_hash(payload_rows: list[tuple[str, float]]) -> str:
    """Compute a deterministic SHA-256 hash over derived baseline parameters."""
    canonical = json.dumps(
        [[name, round(val, 4)] for name, val in sorted(payload_rows)],
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_baselines(engine: Engine | None = None) -> list[SourceBaselineSummary]:
    """Derive and idempotently persist baselines for all eligible in-scope sources."""
    owned_engine = engine is None
    active_engine = engine or get_database_engine()
    summaries: list[SourceBaselineSummary] = []

    try:
        with active_engine.begin() as conn:
            ph01_building_id = conn.execute(
                text("SELECT building_id FROM buildings WHERE building_code = 'PH-01'")
            ).scalar_one_or_none()
            if ph01_building_id is None:
                raise RuntimeError("Building 'PH-01' not found in buildings table.")

            sources = conn.execute(
                text(
                    """
                    SELECT measurement_source_id, source_name
                    FROM measurement_sources
                    WHERE source_name = ANY(:names)
                    ORDER BY measurement_source_id
                    """
                ),
                {"names": list(IN_SCOPE_SOURCE_NAMES)},
            ).mappings().all()

            for src in sources:
                ms_id = int(src["measurement_source_id"])
                sname = str(src["source_name"])

                if sname in BASELINE_EXCLUDED_SOURCES:
                    LOGGER.info("SKIP baseline for %s (excluded intermittent source)", sname)
                    summaries.append(
                        SourceBaselineSummary(
                            source_name=sname,
                            measurement_source_id=ms_id,
                            total_rows=0,
                            train_rows=0,
                            valid_from=None,
                            valid_to=None,
                            slots_written=0,
                            slots_skipped=0,
                            skip_reasons={},
                            pf_params_written=0,
                            content_hash="",
                            status="excluded",
                        )
                    )
                    continue

                df = pd.read_sql_query(
                    text(
                        """
                        SELECT ts, real_power_kw, power_factor_pct
                        FROM interval_telemetry
                        WHERE measurement_source_id = :ms_id
                        ORDER BY ts ASC
                        """
                    ),
                    conn,
                    params={"ms_id": ms_id},
                )
                if df.empty:
                    summaries.append(
                        SourceBaselineSummary(
                            source_name=sname,
                            measurement_source_id=ms_id,
                            total_rows=0,
                            train_rows=0,
                            valid_from=None,
                            valid_to=None,
                            slots_written=0,
                            slots_skipped=168,
                            skip_reasons={},
                            pf_params_written=0,
                            content_hash="",
                            status="insufficient_data",
                        )
                    )
                    continue

                total_rows = len(df)
                train_n = max(1, int(total_rows * BASELINE_TRAIN_FRAC))
                train_df = df.iloc[:train_n].copy()
                train_df["ts"] = pd.to_datetime(train_df["ts"], utc=True)
                train_df["ts_ist"] = train_df["ts"].dt.tz_convert("Asia/Kolkata")
                train_df["how"] = (
                    train_df["ts_ist"].dt.weekday * 24 + train_df["ts_ist"].dt.hour
                )
                train_df["real_power_kw"] = pd.to_numeric(
                    train_df["real_power_kw"], errors="coerce"
                )
                train_df["power_factor_pct"] = pd.to_numeric(
                    train_df["power_factor_pct"], errors="coerce"
                )

                valid_from = train_df["ts"].iloc[0].date()
                valid_to = train_df["ts"].iloc[-1].date()

                rows_to_upsert: list[dict[str, object]] = []
                hash_payload: list[tuple[str, float]] = []
                skip_reasons: dict[int, str] = {}
                slots_written = 0

                for slot in range(168):
                    slot_vals = (
                        train_df.loc[train_df["how"] == slot, "real_power_kw"]
                        .dropna()
                        .to_numpy(dtype=float)
                    )
                    if len(slot_vals) < BASELINE_MIN_OBS_PER_SLOT:
                        skip_reasons[slot] = (
                            f"only {len(slot_vals)} non-null observations "
                            f"(< {BASELINE_MIN_OBS_PER_SLOT})"
                        )
                        continue
                    p10, p50, p90 = np.percentile(slot_vals, [10, 50, 90])
                    for qname, qval in (("p10", p10), ("p50", p50), ("p90", p90)):
                        pname = f"how_{slot:03d}_kw_{qname}"
                        rounded = round(float(qval), 4)
                        hash_payload.append((pname, rounded))
                        rows_to_upsert.append(
                            {
                                "building_id": ph01_building_id,
                                "measurement_source_id": ms_id,
                                "parameter_name": pname,
                                "parameter_value": rounded,
                                "unit": "kW",
                                "valid_from": valid_from,
                                "valid_to": valid_to,
                                "source": BASELINE_SOURCE_TAG,
                            }
                        )
                    slots_written += 1

                pf_vals = train_df["power_factor_pct"].dropna().to_numpy(dtype=float)
                pf_params_written = 0
                if len(pf_vals) >= BASELINE_MIN_OBS_PER_SLOT:
                    pf05, pf50, pf95 = np.percentile(pf_vals, [5, 50, 95])
                    for qname, qval in (("p05", pf05), ("p50", pf50), ("p95", pf95)):
                        pname = f"pf_pct_{qname}"
                        rounded = round(float(qval), 4)
                        hash_payload.append((pname, rounded))
                        rows_to_upsert.append(
                            {
                                "building_id": ph01_building_id,
                                "measurement_source_id": ms_id,
                                "parameter_name": pname,
                                "parameter_value": rounded,
                                "unit": "%",
                                "valid_from": valid_from,
                                "valid_to": valid_to,
                                "source": BASELINE_SOURCE_TAG,
                            }
                        )
                        pf_params_written += 1

                content_hash = _compute_hash(hash_payload)
                for row in rows_to_upsert:
                    row["content_hash"] = content_hash

                if rows_to_upsert:
                    conn.execute(
                        text(
                            """
                            INSERT INTO baseline_parameters (
                                building_id, measurement_source_id, parameter_name,
                                parameter_value, unit, valid_from, valid_to,
                                source, content_hash
                            )
                            VALUES (
                                :building_id, :measurement_source_id, :parameter_name,
                                :parameter_value, :unit, :valid_from, :valid_to,
                                :source, :content_hash
                            )
                            ON CONFLICT (measurement_source_id, parameter_name, valid_from, source)
                            WHERE measurement_source_id IS NOT NULL
                            DO UPDATE SET
                                parameter_value = EXCLUDED.parameter_value,
                                valid_to = EXCLUDED.valid_to,
                                content_hash = EXCLUDED.content_hash
                            """
                        ),
                        rows_to_upsert,
                    )

                LOGGER.info(
                    "Derived baseline for %s: train=%d/%d (%s..%s), slots=%d/168, skipped=%d, pf_params=%d, hash=%s",
                    sname,
                    train_n,
                    total_rows,
                    valid_from,
                    valid_to,
                    slots_written,
                    len(skip_reasons),
                    pf_params_written,
                    content_hash[:12],
                )
                summaries.append(
                    SourceBaselineSummary(
                        source_name=sname,
                        measurement_source_id=ms_id,
                        total_rows=total_rows,
                        train_rows=train_n,
                        valid_from=valid_from,
                        valid_to=valid_to,
                        slots_written=slots_written,
                        slots_skipped=len(skip_reasons),
                        skip_reasons=skip_reasons,
                        pf_params_written=pf_params_written,
                        content_hash=content_hash,
                        status="derived",
                    )
                )
    finally:
        if owned_engine:
            active_engine.dispose()

    return summaries


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Derive and persist historical baselines into baseline_parameters."
    )
    parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    summaries = derive_baselines()
    for item in summaries:
        print(
            f"{item.source_name:28s} status={item.status:10s} "
            f"train={item.train_rows}/{item.total_rows} "
            f"slots={item.slots_written}/168 pf={item.pf_params_written} "
            f"hash={item.content_hash[:12] or '-'}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
