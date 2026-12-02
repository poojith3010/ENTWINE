"""ReplayAdapter over curated ``interval_telemetry`` for the nine in-scope sources."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterator

import psycopg2
import psycopg2.extras

from ingestion.config import get_dsn
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from registry.resolve import ASSET_CODE_TO_KIND, IN_SCOPE_SOURCE_NAMES
from twin.adapters.base import SourceDescriptor, Tick


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ReplayAdapter:
    """Deterministic replay adapter reading ``interval_telemetry`` only.

    Never reads ``simulated_telemetry``, ``state_telemetry``, ``INCOMER``, or
    quarantined feeder sources. Preserves exact ``Decimal`` metric values from
    PostgreSQL so replication is bit-for-bit identical.
    """

    name: str = "replay_interval_telemetry"
    mode: str = "replay"

    def __init__(self, dsn: str | None = None, fetch_size: int = 5000) -> None:
        self._dsn = dsn or get_dsn()
        self._fetch_size = fetch_size
        self._sources_cache: list[SourceDescriptor] | None = None
        self._last_ts_cache: dict[int, datetime | None] | None = None

    def sources(self) -> list[SourceDescriptor]:
        """Return the nine in-scope sources ordered by ``measurement_source_id``."""
        if self._sources_cache is not None:
            return list(self._sources_cache)

        conn = psycopg2.connect(self._dsn)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT measurement_source_id, source_name, entwine_asset_code
                    FROM measurement_sources
                    WHERE source_name = ANY(%s)
                      AND resolution_status = 'resolved'
                    ORDER BY measurement_source_id ASC
                    """,
                    (list(IN_SCOPE_SOURCE_NAMES),),
                )
                rows = cur.fetchall()
        finally:
            conn.close()

        descriptors = [
            SourceDescriptor(
                measurement_source_id=int(ms_id),
                source_name=str(sname),
                entwine_asset_code=str(code),
                asset_kind=ASSET_CODE_TO_KIND[str(code)],
            )
            for ms_id, sname, code in rows
        ]
        self._sources_cache = descriptors
        return list(descriptors)

    def last_timestamp(self, source: SourceDescriptor | int) -> datetime | None:
        """Return the maximum ``ts`` in ``interval_telemetry`` for ``source``."""
        ms_id = (
            source.measurement_source_id
            if isinstance(source, SourceDescriptor)
            else int(source)
        )
        if self._last_ts_cache is None:
            src_ids = [s.measurement_source_id for s in self.sources()]
            conn = psycopg2.connect(self._dsn)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT measurement_source_id, MAX(ts)
                        FROM interval_telemetry
                        WHERE measurement_source_id = ANY(%s)
                        GROUP BY measurement_source_id
                        """,
                        (src_ids,),
                    )
                    self._last_ts_cache = {
                        int(row[0]): _ensure_utc(row[1]) for row in cur.fetchall()
                    }
            finally:
                conn.close()
        return self._last_ts_cache.get(ms_id)

    def data_bounds(self) -> tuple[datetime | None, datetime | None]:
        """Return ``(min_ts, max_ts)`` across all nine in-scope sources."""
        src_ids = [s.measurement_source_id for s in self.sources()]
        conn = psycopg2.connect(self._dsn)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT MIN(ts), MAX(ts)
                    FROM interval_telemetry
                    WHERE measurement_source_id = ANY(%s)
                    """,
                    (src_ids,),
                )
                row = cur.fetchone()
                if not row:
                    return None, None
                return _ensure_utc(row[0]), _ensure_utc(row[1])
        finally:
            conn.close()

    def ticks(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Iterator[Tick]:
        """Stream ordered ``Tick`` objects from ``interval_telemetry``."""
        src_ids = [s.measurement_source_id for s in self.sources()]
        if not src_ids:
            return

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        cols_sql = ", ".join(INTERVAL_METRIC_COLUMNS)

        conn = psycopg2.connect(self._dsn)
        try:
            # Named server-side cursor streams 281,987 rows with bounded RAM.
            with conn.cursor(name="twin_replay_cursor") as cur:
                cur.itersize = self._fetch_size
                cur.execute(
                    f"""
                    SELECT ts, measurement_source_id, {cols_sql}
                    FROM interval_telemetry
                    WHERE measurement_source_id = ANY(%s)
                      AND (%s IS NULL OR ts >= %s)
                      AND (%s IS NULL OR ts <= %s)
                    ORDER BY ts ASC, measurement_source_id ASC
                    """,
                    (src_ids, start_utc, start_utc, end_utc, end_utc),
                )

                current_ts: datetime | None = None
                current_rows: dict[int, dict[str, Decimal | None]] = {}

                for raw_row in cur:
                    ts = _ensure_utc(raw_row[0])
                    assert ts is not None
                    ms_id = int(raw_row[1])
                    metrics = {
                        col: raw_row[2 + idx]
                        for idx, col in enumerate(INTERVAL_METRIC_COLUMNS)
                    }

                    if current_ts is not None and ts != current_ts:
                        yield Tick(time=current_ts, rows=current_rows)
                        current_rows = {}

                    current_ts = ts
                    current_rows[ms_id] = metrics

                if current_ts is not None and current_rows:
                    yield Tick(time=current_ts, rows=current_rows)
        finally:
            conn.close()
