"""Persistent model registry helpers for cached CAFA and GrCF artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import Engine

from models.cafa_detector import CafaModel, load_cafa_model
from models.grcf_explainer import GrcfModel, load_grcf_model

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
ARTIFACTS_ROOT: Final[Path] = Path(
    os.getenv("TWIN_ARTIFACTS_DIR", str(REPO_ROOT / "artifacts" / "models"))
)


@dataclass(frozen=True)
class LoadedAssetModels:
    """Cached per-asset models loaded once for a sync or worker process."""

    measurement_source_id: int
    asset_code: str
    cafa_model_id: int
    cafa_version: str
    cafa_model: CafaModel
    grcf_model_id: int | None = None
    grcf_version: str | None = None
    grcf_model: GrcfModel | None = None


def sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_artifact_path(artifact_path: str | Path) -> Path:
    """Resolve stored artifact path relative to repo root if not absolute."""
    path = Path(artifact_path)
    return path if path.is_absolute() else (REPO_ROOT / path)


def relative_artifact_path(path: Path) -> str:
    """Store artifact path relative to repo root when inside the repo."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(resolved)


def current_git_commit() -> str | None:
    """Return short HEAD SHA if git is available, else None."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and sha else None
    except (OSError, subprocess.SubprocessError):
        return None


def register_model_record(
    engine: Engine,
    *,
    measurement_source_id: int,
    model_kind: str,
    version: str,
    train_start: datetime | None,
    train_end: datetime | None,
    feature_list: list[str],
    hyperparams: dict[str, Any],
    metrics: dict[str, Any],
    artifact_path: str,
    artifact_sha256: str,
    git_commit: str | None,
) -> int:
    """Deactivate prior versions of ``(source, kind)`` and upsert the new version."""
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE model_registry
                SET is_active = FALSE
                WHERE measurement_source_id = :ms_id
                  AND model_kind = :kind
                  AND version <> :version
                  AND is_active = TRUE
                """
            ),
            {"ms_id": int(measurement_source_id), "kind": model_kind, "version": version},
        )
        row = conn.execute(
            text(
                """
                INSERT INTO model_registry (
                    measurement_source_id, model_kind, version,
                    train_start, train_end, feature_list, hyperparams, metrics,
                    artifact_path, artifact_sha256, git_commit, is_active
                ) VALUES (
                    :ms_id, :kind, :version,
                    :train_start, :train_end,
                    CAST(:feature_list AS jsonb),
                    CAST(:hyperparams AS jsonb),
                    CAST(:metrics AS jsonb),
                    :artifact_path, :artifact_sha256, :git_commit, TRUE
                )
                ON CONFLICT (measurement_source_id, model_kind, version)
                DO UPDATE SET
                    train_start = EXCLUDED.train_start,
                    train_end = EXCLUDED.train_end,
                    feature_list = EXCLUDED.feature_list,
                    hyperparams = EXCLUDED.hyperparams,
                    metrics = EXCLUDED.metrics,
                    artifact_path = EXCLUDED.artifact_path,
                    artifact_sha256 = EXCLUDED.artifact_sha256,
                    git_commit = EXCLUDED.git_commit,
                    created_at = now(),
                    is_active = TRUE
                RETURNING model_id
                """
            ),
            {
                "ms_id": int(measurement_source_id),
                "kind": model_kind,
                "version": version,
                "train_start": train_start,
                "train_end": train_end,
                "feature_list": json.dumps(feature_list),
                "hyperparams": json.dumps(hyperparams),
                "metrics": json.dumps(metrics),
                "artifact_path": artifact_path,
                "artifact_sha256": artifact_sha256,
                "git_commit": git_commit,
            },
        ).scalar_one()
        return int(row)


def list_registered_models(
    engine: Engine,
    *,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """Return model registry entries enriched with source and canonical asset code."""
    where_clause = "WHERE mr.is_active = TRUE" if active_only else ""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                SELECT mr.model_id,
                       mr.measurement_source_id,
                       ms.source_name,
                       ms.entwine_asset_code AS asset_code,
                       mr.model_kind,
                       mr.version,
                       mr.train_start,
                       mr.train_end,
                       mr.feature_list,
                       mr.hyperparams,
                       mr.metrics,
                       mr.artifact_path,
                       mr.artifact_sha256,
                       mr.git_commit,
                       mr.created_at,
                       mr.is_active
                FROM model_registry mr
                JOIN measurement_sources ms
                  ON ms.measurement_source_id = mr.measurement_source_id
                {where_clause}
                ORDER BY ms.measurement_source_id ASC, mr.model_kind ASC, mr.created_at DESC
                """
            )
        ).mappings()
        return [dict(r) for r in rows]


def load_active_cafa_models(
    engine: Engine,
) -> dict[int, tuple[int, str, str, CafaModel]]:
    """Load all active CAFA models keyed by ``measurement_source_id``."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT mr.model_id,
                       mr.measurement_source_id,
                       ms.entwine_asset_code AS asset_code,
                       mr.version,
                       mr.artifact_path
                FROM model_registry mr
                JOIN measurement_sources ms
                  ON ms.measurement_source_id = mr.measurement_source_id
                WHERE mr.is_active = TRUE
                  AND mr.model_kind = 'cafa'
                """
            )
        ).mappings().all()

    loaded: dict[int, tuple[int, str, str, CafaModel]] = {}
    for row in rows:
        path = resolve_artifact_path(row["artifact_path"])
        if not path.exists():
            continue
        model = load_cafa_model(path)
        loaded[int(row["measurement_source_id"])] = (
            int(row["model_id"]),
            str(row["asset_code"]),
            str(row["version"]),
            model,
        )
    return loaded


def load_active_grcf_model(
    engine: Engine,
    measurement_source_id: int,
) -> tuple[int, str, GrcfModel] | None:
    """Load the active GrCF model for one ``measurement_source_id``."""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT model_id, version, artifact_path
                FROM model_registry
                WHERE measurement_source_id = :ms_id
                  AND model_kind = 'grcf'
                  AND is_active = TRUE
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"ms_id": int(measurement_source_id)},
        ).mappings().first()

    if row is None:
        return None
    path = resolve_artifact_path(row["artifact_path"])
    if not path.exists():
        return None
    return int(row["model_id"]), str(row["version"]), load_grcf_model(path)
