"""Tests for the single canonical asset-code resolver."""

from __future__ import annotations

from registry.resolve import (
    IN_SCOPE_ASSET_CODES,
    IN_SCOPE_SOURCE_NAMES,
    is_in_scope_asset,
    resolve_asset_code,
)


def test_legacy_aliases_resolve() -> None:
    assert resolve_asset_code("PH-A-MAIN") == "PH-01-A"
    assert resolve_asset_code("ph-a-main") == "PH-01-A"
    assert resolve_asset_code("PH-A-BLK") == "PH-01"


def test_canonical_and_source_names_resolve() -> None:
    for code in IN_SCOPE_ASSET_CODES:
        assert resolve_asset_code(code) == code
        assert is_in_scope_asset(code) is True

    for sname in IN_SCOPE_SOURCE_NAMES:
        resolved = resolve_asset_code(sname)
        assert resolved in IN_SCOPE_ASSET_CODES
        assert is_in_scope_asset(sname) is True


def test_out_of_scope_and_unknown_codes() -> None:
    assert is_in_scope_asset("PH-01-MAIN") is False
    assert is_in_scope_asset("TBD") is False
    assert is_in_scope_asset("POWERHOUSE_1.FROM_POWERHOUSE_2") is False
    assert is_in_scope_asset("POWERHOUSE_1.TO_POWERHOUSE_2") is False
    assert is_in_scope_asset("POWERHOUSE_1.POWERHOUSE_1_INCOMER") is False
    assert resolve_asset_code("UNKNOWN-999") == "UNKNOWN-999"
    assert is_in_scope_asset("UNKNOWN-999") is False
