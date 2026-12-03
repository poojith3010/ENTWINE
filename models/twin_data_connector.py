"""Data access layer for retrieving digital twin telemetry.

Provides the models with a decoupled bridge to TimescaleDB, returning wide
UTC-indexed pandas DataFrames from ``interval_telemetry`` via
``measurement_sources`` for all nine in-scope Powerhouse 1 sources.

NOTE: The legacy ``state_telemetry`` table (Block A EAV prototype) is deprecated;
use ``interval_telemetry`` (or ``v_state_telemetry_compat`` for legacy EAV
consumers) instead.
"""

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
from typing import Final, Optional

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from registry.resolve import IN_SCOPE_SOURCE_NAMES, resolve_asset_code

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
logger = logging.getLogger("models.data_connector")

# Map raw database columns to the exact snake_case format required by CAFA/GrCF
COLUMN_MAPPING = {
    "Real Power (kW)": "real_power_kw",
    "Real Power A (kW)": "real_power_a_kw",
    "Real Power B (kW)": "real_power_b_kw",
    "Real Power C (kW)": "real_power_c_kw",
    "Current Avg (A)": "current_avg_a",
    "Current A (A)": "current_a_a",
    "Current B (A)": "current_b_a",
    "Current C (A)": "current_c_a",
    "Voltage L-N Avg (V)": "voltage_ln_avg_v",
    "Voltage L-L Avg (V)": "voltage_ll_avg_v",
    "Frequency (Hz)": "frequency_hz",
    "Power Factor (%)": "power_factor_pct",
    "Apparent Power (kVA)": "apparent_power_kva"
}

def get_database_engine(custom_url: Optional[str] = None) -> Engine:
    """Create a SQLAlchemy engine using project-root .env credentials.

    Defaults match docker-compose.yml so the engine works even if the
    caller has not called load_dotenv previously.
    """
    if custom_url:
        return create_engine(custom_url)

    env_path = Path(__file__).resolve().parent.parent / ".env"
    load_dotenv(dotenv_path=env_path, override=False)

    db_user     = os.getenv("DB_USER",     "entwine_admin")
    db_password = os.getenv("DB_PASSWORD", "change_me_now")
    db_host     = os.getenv("DB_HOST",     "localhost")
    db_port     = os.getenv("DB_PORT",     "5432")
    db_name     = os.getenv("DB_NAME",     "entwine_twin")
    url = (
        f"postgresql+psycopg2://{db_user}:{db_password}"
        f"@{db_host}:{db_port}/{db_name}"
    )
    return create_engine(url, pool_pre_ping=True)

# All 17 canonical wide telemetry metric columns in interval_telemetry
INTERVAL_METRIC_COLUMNS: Final[tuple[str, ...]] = (
    "real_power_kw",
    "real_power_a_kw",
    "real_power_b_kw",
    "real_power_c_kw",
    "reactive_energy_kvarh",
    "real_energy_kwh",
    "apparent_energy_kvah",
    "apparent_energy_into_load_kvah",
    "apparent_power_kva",
    "current_avg_a",
    "current_a_a",
    "current_b_a",
    "current_c_a",
    "voltage_ll_avg_v",
    "voltage_ln_avg_v",
    "frequency_hz",
    "power_factor_pct",
)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_asset_telemetry_df(
    asset_code: str,
    engine: Optional[Engine] = None,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> pd.DataFrame:
    """Retrieve wide UTC-indexed telemetry from ``interval_telemetry`` for any in-scope asset.

    Resolves legacy aliases (e.g. ``PH-A-MAIN`` -> ``PH-01-A``) via
    ``registry.resolve.resolve_asset_code``. Out-of-scope or quarantined sources
    return an empty DataFrame.
    """
    if engine is None:
        engine = get_database_engine()

    canonical_code = resolve_asset_code(asset_code)
    start_utc = _ensure_utc(start)
    end_utc = _ensure_utc(end)

    cols_sql = ", ".join(f"it.{col}" for col in INTERVAL_METRIC_COLUMNS)
    query = text(
        f"""
        SELECT it.ts AS time, {cols_sql}
        FROM interval_telemetry AS it
        JOIN measurement_sources AS ms
          ON ms.measurement_source_id = it.measurement_source_id
        WHERE ms.entwine_asset_code = :asset_code
          AND ms.resolution_status = 'resolved'
          AND ms.source_name = ANY(:in_scope_sources)
          AND (:start_ts IS NULL OR it.ts >= :start_ts)
          AND (:end_ts IS NULL OR it.ts <= :end_ts)
        ORDER BY it.ts ASC
        """
    )

    logger.info(
        "Querying unified interval_telemetry for asset: %s (resolved=%s)",
        asset_code,
        canonical_code,
    )
    try:
        with engine.connect() as conn:
            df_wide = pd.read_sql_query(
                query,
                conn,
                params={
                    "asset_code": canonical_code,
                    "in_scope_sources": list(IN_SCOPE_SOURCE_NAMES),
                    "start_ts": start_utc,
                    "end_ts": end_utc,
                },
            )
    except SQLAlchemyError as exc:
        logger.error("Database connection or execution failed: %s", exc)
        raise ConnectionError(f"Failed to retrieve data for {asset_code}.") from exc

    if df_wide.empty:
        logger.warning("No telemetry data found for asset code: %s", asset_code)
        return pd.DataFrame()

    df_wide["time"] = pd.to_datetime(df_wide["time"], utc=True)
    df_wide.set_index("time", inplace=True)
    for col in INTERVAL_METRIC_COLUMNS:
        if col in df_wide.columns:
            df_wide[col] = pd.to_numeric(df_wide[col], errors="coerce").astype(float)
    df_wide.sort_index(ascending=True, inplace=True)

    logger.info(
        "Successfully loaded %d records with %d sensor columns for %s.",
        len(df_wide),
        len(df_wide.columns),
        canonical_code,
    )
    return df_wide


def get_building_state_df(meter_code: str, engine: Optional[Engine] = None) -> pd.DataFrame:
    """
    Retrieve historical wide-format telemetry for a specific asset or legacy meter.

    Resolves legacy meter codes (e.g. ``PH-A-MAIN`` -> ``PH-01-A``) and reads
    directly from ``interval_telemetry`` via ``measurement_sources``.

    Args:
        meter_code: Asset or legacy meter code (e.g., ``'PH-01-A'`` or ``'PH-A-MAIN'``).
        engine: Optional injected SQLAlchemy Engine for testing.

    Returns:
        A chronologically sorted, UTC timezone-aware pandas DataFrame where
        the index is ``'time'`` and the columns are canonical snake_case metrics.
    """
    return get_asset_telemetry_df(meter_code, engine=engine)