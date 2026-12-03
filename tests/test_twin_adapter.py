"""Tests for SourceAdapter protocol and ReplayAdapter scope isolation."""

from __future__ import annotations

import inspect
from datetime import datetime, timezone

from registry.resolve import IN_SCOPE_SOURCE_NAMES, OUT_OF_SCOPE_SOURCES
from twin.adapters.base import SourceAdapter
from twin.adapters.replay import ReplayAdapter


def test_replay_adapter_satisfies_protocol_and_scope() -> None:
    adapter = ReplayAdapter()
    assert isinstance(adapter, SourceAdapter)
    assert adapter.mode == "replay"

    sources = adapter.sources()
    assert len(sources) == 9
    names = {s.source_name for s in sources}
    assert names == set(IN_SCOPE_SOURCE_NAMES)
    assert names.isdisjoint(OUT_OF_SCOPE_SOURCES)


def test_replay_adapter_never_reads_simulated_telemetry() -> None:
    for method in (ReplayAdapter.sources, ReplayAdapter.last_timestamp, ReplayAdapter.ticks):
        src_code = inspect.getsource(method)
        assert "simulated_telemetry" not in src_code
        assert "state_telemetry" not in src_code


def test_replay_adapter_ticks_ordered_and_bounded() -> None:
    adapter = ReplayAdapter()
    start = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    end = datetime(2025, 1, 1, 1, 0, tzinfo=timezone.utc)
    ticks = list(adapter.ticks(start=start, end=end))
    assert len(ticks) == 5
    assert [t.time for t in ticks] == sorted(t.time for t in ticks)
    for t in ticks:
        assert start <= t.time <= end
        assert len(t.rows) > 0
