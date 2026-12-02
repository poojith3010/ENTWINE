-- =============================================================================
-- ENTWINE — Phase 3: Model Registry, Anomaly Episodes v2, Async Jobs, and
-- CAFA Fairness Audit Results
-- Migration: 005_twin_intelligence_layer.sql
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. model_registry — versioned per-asset cached models (CAFA & GrCF)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_registry (
    model_id              SERIAL       PRIMARY KEY,
    measurement_source_id INTEGER      NOT NULL
                              REFERENCES measurement_sources(measurement_source_id),
    model_kind            TEXT         NOT NULL,   -- 'cafa' | 'grcf'
    version               TEXT         NOT NULL,
    train_start           TIMESTAMPTZ,
    train_end             TIMESTAMPTZ,
    feature_list          JSONB        NOT NULL,
    hyperparams           JSONB        NOT NULL,
    metrics               JSONB        NOT NULL,
    artifact_path         TEXT         NOT NULL,
    artifact_sha256       TEXT         NOT NULL,
    git_commit            TEXT,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    is_active             BOOLEAN      NOT NULL DEFAULT TRUE,
    UNIQUE (measurement_source_id, model_kind, version)
);

CREATE INDEX IF NOT EXISTS idx_model_registry_active
    ON model_registry (measurement_source_id, model_kind)
    WHERE is_active = TRUE;

-- ---------------------------------------------------------------------------
-- 2. anomaly_events v2 — non-destructive evolution supporting episodes across
--    both meters and equipment (MAIN_VCB, DG_1) while keeping v1 working.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS anomaly_events (
    time                         TIMESTAMPTZ NOT NULL,
    meter_id                     BIGINT      REFERENCES meters(meter_id),
    detector_type                VARCHAR(64) NOT NULL,
    counterfactual_data          JSONB,
    natural_language_explanation TEXT
);

-- Backup existing pre-v2 rows once before deduplicating/evolving
DO $$
BEGIN
    IF to_regclass('anomaly_events_legacy_backup') IS NULL THEN
        CREATE TABLE anomaly_events_legacy_backup AS
        SELECT * FROM anomaly_events;
    END IF;
END $$;

ALTER TABLE anomaly_events
    ALTER COLUMN meter_id DROP NOT NULL,
    ALTER COLUMN counterfactual_data DROP NOT NULL;

ALTER TABLE anomaly_events
    ADD COLUMN IF NOT EXISTS anomaly_id            BIGSERIAL,
    ADD COLUMN IF NOT EXISTS measurement_source_id INTEGER REFERENCES measurement_sources(measurement_source_id),
    ADD COLUMN IF NOT EXISTS asset_code            TEXT,
    ADD COLUMN IF NOT EXISTS start_time            TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS end_time              TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS peak_time             TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS severity              TEXT,
    ADD COLUMN IF NOT EXISTS anomaly_score         DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS peak_residual_kw      DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS observed_window       JSONB,
    ADD COLUMN IF NOT EXISTS residual_series       JSONB,
    ADD COLUMN IF NOT EXISTS causal_graph          JSONB,
    ADD COLUMN IF NOT EXISTS correlated_event_ids  INTEGER[],
    ADD COLUMN IF NOT EXISTS explanation_status    TEXT NOT NULL DEFAULT 'not_requested',
    ADD COLUMN IF NOT EXISTS model_id              INTEGER REFERENCES model_registry(model_id),
    ADD COLUMN IF NOT EXISTS status                TEXT NOT NULL DEFAULT 'new';

-- Deduplicate exact duplicate legacy rows before adding unique index
DELETE FROM anomaly_events a
USING anomaly_events b
WHERE a.ctid < b.ctid
  AND a.time = b.time
  AND a.meter_id IS NOT DISTINCT FROM b.meter_id
  AND a.detector_type = b.detector_type;

-- Backfill v2 metadata on legacy Block A rows
UPDATE anomaly_events ae
SET measurement_source_id = ms.measurement_source_id,
    asset_code = COALESCE(ae.asset_code, m.meter_code),
    start_time = COALESCE(ae.start_time, ae.time),
    end_time = COALESCE(ae.end_time, ae.time),
    peak_time = COALESCE(ae.peak_time, ae.time),
    explanation_status = CASE
        WHEN ae.counterfactual_data IS NOT NULL THEN 'done'
        ELSE ae.explanation_status
    END
FROM meters m
JOIN measurement_sources ms ON ms.source_name = 'POWERHOUSE_1.A_BLOCK'
WHERE ae.meter_id = m.meter_id
  AND m.meter_code = 'PH-A-MAIN'
  AND ae.measurement_source_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_anomaly_events_id
    ON anomaly_events (anomaly_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_anomaly_events_episode
    ON anomaly_events (measurement_source_id, start_time, detector_type)
    WHERE measurement_source_id IS NOT NULL AND start_time IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_anomaly_events_ms_time
    ON anomaly_events (measurement_source_id, start_time DESC);

-- ---------------------------------------------------------------------------
-- 3. twin_jobs — persistent async job queue (GrCF explanations, etc.)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_jobs (
    job_id      UUID        PRIMARY KEY,
    kind        TEXT        NOT NULL,
    status      TEXT        NOT NULL DEFAULT 'queued',  -- 'queued'|'running'|'done'|'failed'
    params      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    result_ref  JSONB,
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_twin_jobs_status
    ON twin_jobs (status, created_at ASC);

-- ---------------------------------------------------------------------------
-- 4. cafa_audit_results — CAFA fairness / separability audit records
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cafa_audit_results (
    audit_id              SERIAL           PRIMARY KEY,
    measurement_source_id INTEGER          REFERENCES measurement_sources(measurement_source_id),
    asset_code            TEXT             NOT NULL,
    stratum               TEXT             NOT NULL DEFAULT 'overall',
    rho                   DOUBLE PRECISION,
    applicable            BOOLEAN,
    fault_metrics         JSONB,
    recall_disparity      DOUBLE PRECISION,
    n_samples             INTEGER,
    status                TEXT             NOT NULL,
    detail                TEXT,
    created_at            TIMESTAMPTZ      NOT NULL DEFAULT now()
);
