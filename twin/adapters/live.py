"""Live SourceAdapter implementation for real-time Powerhouse 1 telemetry."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg2

from ingestion.config import get_dsn
from models.twin_data_connector import INTERVAL_METRIC_COLUMNS
from registry.resolve import (
    ASSET_CODE_TO_KIND,
    ASSET_CODE_TO_SOURCE,
    IN_SCOPE_SOURCE_NAMES,
    is_in_scope_asset,
    resolve_asset_code,
)
from twin.adapters.base import SourceDescriptor, Tick


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_decimal_or_none(value: Any) -> Decimal | None:
    """Convert numeric values cleanly to ``Decimal`` while preserving ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if dec.is_finite() else None


def normalize_metric_payload(metrics: Mapping[str, Any]) -> dict[str, Decimal | None]:
    """Normalize an incoming asset payload to the 17 canonical metric columns."""
    normalized: dict[str, Decimal | None] = {}
    for col in INTERVAL_METRIC_COLUMNS:
        normalized[col] = to_decimal_or_none(metrics.get(col))
    return normalized


class LiveBufferAdapter:
    """``SourceAdapter`` implementation (``mode = 'live'``) over buffered live ticks.

    Resolves the nine in-scope Powerhouse 1 assets from ``measurement_sources``
    (or an injected descriptor list for unit testing) and streams queued live
    ``Tick`` objects chronologically into ``run_sync`` without touching
    ``interval_telemetry`` or ``simulated_telemetry``.
    """

    name: str = "live_telemetry_stream"
    mode: str = "live"

    def __init__(
        self,
        dsn: str | None = None,
        descriptors: Iterable[SourceDescriptor] | None = None,
    ) -> None:
        self._dsn = dsn or get_dsn()
        self._sources_cache: list[SourceDescriptor] | None = (
            list(descriptors) if descriptors is not None else None
        )
        self._buffer: list[Tick] = []
        self._last_ts: dict[int, datetime | None] = {}

    def sources(self) -> list[SourceDescriptor]:
        """Return the nine in-scope descriptors ordered by ``measurement_source_id``."""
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

    def resolve_descriptor(self, asset_or_source: str) -> SourceDescriptor:
        """Resolve an asset code, legacy alias, or source name to its descriptor."""
        if not is_in_scope_asset(asset_or_source):
            raise ValueError(
                f"Asset or source '{asset_or_source}' is out of scope for the Powerhouse 1 digital twin."
            )
        canonical_asset = resolve_asset_code(asset_or_source)
        target_source = ASSET_CODE_TO_SOURCE[canonical_asset]
        for desc in self.sources():
            if desc.entwine_asset_code == canonical_asset or desc.source_name == target_source:
                return desc
        raise ValueError(f"Resolved asset '{canonical_asset}' not found in measurement_sources.")

    def push_reading(
        self,
        timestamp: datetime,
        readings_by_asset: Mapping[str, Mapping[str, Any]],
    ) -> Tick:
        """Normalize and append a live tick across one or more in-scope assets."""
        ts_utc = _ensure_utc(timestamp)
        assert ts_utc is not None
        rows: dict[int, Mapping[str, Decimal | None]] = {}
        for key, metrics in readings_by_asset.items():
            desc = self.resolve_descriptor(key)
            rows[desc.measurement_source_id] = normalize_metric_payload(metrics)
            prev = self._last_ts.get(desc.measurement_source_id)
            if prev is None or ts_utc > prev:
                self._last_ts[desc.measurement_source_id] = ts_utc

        tick = Tick(time=ts_utc, rows=rows)
        self._buffer.append(tick)
        return tick

    def last_timestamp(self, source: SourceDescriptor | int) -> datetime | None:
        """Return the newest timestamp buffered for ``source``, if any."""
        ms_id = (
            source.measurement_source_id
            if isinstance(source, SourceDescriptor)
            else int(source)
        )
        return self._last_ts.get(ms_id)

    def ticks(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Iterator[Tick]:
        """Yield buffered live ticks in ascending timestamp order."""
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        ordered = sorted(self._buffer, key=lambda t: t.time)
        for tick in ordered:
            if start_utc is not None and tick.time < start_utc:
                continue
            if end_utc is not None and tick.time > end_utc:
                continue
            yield tick
