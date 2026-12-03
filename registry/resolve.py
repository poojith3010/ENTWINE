"""Single canonical asset-code resolver for the ENTWINE digital twin.

Maps legacy Block A prototype identifiers (``PH-A-MAIN``, ``PH-A-BLK``) to
canonical Powerhouse 1 identifiers (``PH-01-A``, ``PH-01``) and defines the
authoritative list of the nine in-scope curated telemetry sources.
"""

from __future__ import annotations

from typing import Final

# Legacy Block A prototype codes superseded by PH-01 / PH-01-A
LEGACY_ASSET_ALIASES: Final[dict[str, str]] = {
    "PH-A-MAIN": "PH-01-A",
    "PH-A-BLK": "PH-01",
}

# Exactly the nine curated sources in scope for the ENTWINE digital twin
IN_SCOPE_SOURCES: Final[tuple[tuple[str, str, str], ...]] = (
    ("POWERHOUSE_1.A_BLOCK", "PH-01-A", "meter"),
    ("POWERHOUSE_1.B_BLOCK", "PH-01-B", "meter"),
    ("POWERHOUSE_1.B_BLOCK_UPS", "PH-01-B-UPS", "meter"),
    ("POWERHOUSE_1.C_BLOCK", "PH-01-C", "meter"),
    ("POWERHOUSE_1.D_BLOCK", "PH-01-D", "meter"),
    ("POWERHOUSE_1.E_BLOCK", "PH-01-E", "meter"),
    ("POWERHOUSE_1.LIGHTING", "PH-01-LTG", "meter"),
    ("POWERHOUSE_1.MAIN_VCB", "PH-01-MAIN-VCB", "equipment"),
    ("POWERHOUSE_1.DG_1", "PH-01-DG1", "equipment"),
)

IN_SCOPE_ASSET_CODES: Final[tuple[str, ...]] = tuple(
    asset_code for _, asset_code, _ in IN_SCOPE_SOURCES
)

IN_SCOPE_SOURCE_NAMES: Final[tuple[str, ...]] = tuple(
    source_name for source_name, _, _ in IN_SCOPE_SOURCES
)

SOURCE_TO_ASSET_CODE: Final[dict[str, str]] = {
    source_name: asset_code for source_name, asset_code, _ in IN_SCOPE_SOURCES
}

ASSET_CODE_TO_SOURCE: Final[dict[str, str]] = {
    asset_code: source_name for source_name, asset_code, _ in IN_SCOPE_SOURCES
}

ASSET_CODE_TO_KIND: Final[dict[str, str]] = {
    asset_code: asset_kind for _, asset_code, asset_kind in IN_SCOPE_SOURCES
}

# Out-of-scope / quarantined sources that must never receive twin state
OUT_OF_SCOPE_CODES: Final[frozenset[str]] = frozenset(
    {"PH-01-MAIN", "TBD"}
)
OUT_OF_SCOPE_SOURCES: Final[frozenset[str]] = frozenset(
    {
        "POWERHOUSE_1.POWERHOUSE_1_INCOMER",
        "POWERHOUSE_1.FROM_POWERHOUSE_2",
        "POWERHOUSE_1.TO_POWERHOUSE_2",
    }
)


def resolve_asset_code(asset_code: str) -> str:
    """Resolve an asset or legacy meter code to its canonical ENTWINE code.

    Examples:
        ``resolve_asset_code("PH-A-MAIN")`` -> ``"PH-01-A"``
        ``resolve_asset_code("PH-A-BLK")``  -> ``"PH-01"``
        ``resolve_asset_code("PH-01-B")``   -> ``"PH-01-B"``
        ``resolve_asset_code("POWERHOUSE_1.A_BLOCK")`` -> ``"PH-01-A"``

    Unknown codes are returned stripped (preserving caller error handling).
    """
    cleaned = asset_code.strip()
    if not cleaned:
        return cleaned
    upper = cleaned.upper()
    if upper in LEGACY_ASSET_ALIASES:
        return LEGACY_ASSET_ALIASES[upper]
    if cleaned in SOURCE_TO_ASSET_CODE:
        return SOURCE_TO_ASSET_CODE[cleaned]
    if upper in ASSET_CODE_TO_SOURCE:
        return upper
    return cleaned


def is_in_scope_asset(asset_code: str) -> bool:
    """Return True if ``asset_code`` (or its resolved alias) is one of the 9 in-scope assets."""
    return resolve_asset_code(asset_code) in ASSET_CODE_TO_SOURCE
