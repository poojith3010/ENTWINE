"""Pluggable SourceAdapter protocol and shared data structures.

All physical-to-twin ingestion flows through ``SourceAdapter`` so that a future
live SCADA/Modbus adapter can replace ``ReplayAdapter`` without touching the
sync loop, quality checks, model scoring, or persistence layers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Iterator, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class SourceDescriptor:
    """Metadata describing one of the nine in-scope measurement sources."""

    measurement_source_id: int
    source_name: str
    entwine_asset_code: str
    asset_kind: str  # 'meter' | 'equipment'


@dataclass(frozen=True)
class Tick:
    """One chronological timestamp across all reporting sources at that instant."""

    time: datetime
    rows: dict[int, Mapping[str, Decimal | None]]


@runtime_checkable
class SourceAdapter(Protocol):
    """Protocol implemented by replay and future live telemetry adapters."""

    name: str
    mode: str  # 'replay' | 'live'

    def sources(self) -> list[SourceDescriptor]:
        """Return the nine in-scope source descriptors."""
        ...

    def ticks(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Iterator[Tick]:
        """Yield ordered ``Tick`` objects, one per distinct timestamp."""
        ...

    def last_timestamp(self, source: SourceDescriptor | int) -> datetime | None:
        """Return the final available timestamp for a source (for ``source_ended``)."""
        ...
