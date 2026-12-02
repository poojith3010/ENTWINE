-- =============================================================================
-- ENTWINE — Phase 2: Digital Twin Shadow State, History, Sync Runs,
-- Quality/Physics Checks, and Energy Balance
-- Migration: 004_twin_shadow_state.sql
--
-- Metric columns and types mirror interval_telemetry exactly (no precision loss).
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. twin_state — latest replicated + evaluated state (exactly 9 rows)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_state (
    measurement_source_id          INTEGER          PRIMARY KEY
                                       REFERENCES measurement_sources(measurement_source_id),
    asset_kind                     TEXT             NOT NULL,   -- 'meter' | 'equipment'
    source_mode                    TEXT             NOT NULL,   -- 'replay'
    as_of_time                     TIMESTAMPTZ,
    -- 17 metric columns, identical names and types to interval_telemetry
    real_power_kw                  NUMERIC(12,4),
    real_power_a_kw                NUMERIC(12,4),
    real_power_b_kw                NUMERIC(12,4),
    real_power_c_kw                NUMERIC(12,4),
    reactive_energy_kvarh          NUMERIC(16,4),
    real_energy_kwh                NUMERIC(16,4),
    apparent_energy_kvah           NUMERIC(16,4),
    apparent_energy_into_load_kvah NUMERIC(16,4),
    apparent_power_kva             NUMERIC(12,4),
    current_avg_a                  NUMERIC(12,4),
    current_a_a                    NUMERIC(12,4),
    current_b_a                    NUMERIC(12,4),
    current_c_a                    NUMERIC(12,4),
    voltage_ll_avg_v               NUMERIC(12,4),
    voltage_ln_avg_v               NUMERIC(12,4),
    frequency_hz                   NUMERIC(10,4),
    power_factor_pct               NUMERIC(10,4),
    -- Twin derived & status columns
    expected_real_power_kw         DOUBLE PRECISION,
    expected_basis                 TEXT,                        -- 'in_sample' | 'out_of_sample' | NULL
    residual_kw                    DOUBLE PRECISION,
    health_score                   DOUBLE PRECISION,            -- stays NULL until defined
    staleness_sec                  DOUBLE PRECISION,
    data_quality_flag              TEXT,                        -- 'ok' | 'warn' | 'fail' | 'gap'
    source_status                  TEXT,                        -- 'active' | 'source_ended' | 'no_data'
    active_alarm_count             INTEGER,                     -- NULL when semantics not established
    sync_run_id                    UUID,
    updated_at                     TIMESTAMPTZ      NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- 2. twin_state_history — full replica of every replayed interval (hypertable)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_state_history (
    time                           TIMESTAMPTZ      NOT NULL,
    measurement_source_id          INTEGER          NOT NULL
                                       REFERENCES measurement_sources(measurement_source_id),
    -- 17 metric columns, identical names and types to interval_telemetry
    real_power_kw                  NUMERIC(12,4),
    real_power_a_kw                NUMERIC(12,4),
    real_power_b_kw                NUMERIC(12,4),
    real_power_c_kw                NUMERIC(12,4),
    reactive_energy_kvarh          NUMERIC(16,4),
    real_energy_kwh                NUMERIC(16,4),
    apparent_energy_kvah           NUMERIC(16,4),
    apparent_energy_into_load_kvah NUMERIC(16,4),
    apparent_power_kva             NUMERIC(12,4),
    current_avg_a                  NUMERIC(12,4),
    current_a_a                    NUMERIC(12,4),
    current_b_a                    NUMERIC(12,4),
    current_c_a                    NUMERIC(12,4),
    voltage_ll_avg_v               NUMERIC(12,4),
    voltage_ln_avg_v               NUMERIC(12,4),
    frequency_hz                   NUMERIC(10,4),
    power_factor_pct               NUMERIC(10,4),
    -- Twin derived columns
    expected_real_power_kw         DOUBLE PRECISION,
    expected_basis                 TEXT,
    residual_kw                    DOUBLE PRECISION,
    data_quality_flag              TEXT,
    sync_run_id                    UUID,
    PRIMARY KEY (time, measurement_source_id)
);

SELECT create_hypertable(
    'twin_state_history',
    'time',
    chunk_time_interval => INTERVAL '1 month',
    if_not_exists       => TRUE
);

CREATE INDEX IF NOT EXISTS idx_tsh_msource_time
    ON twin_state_history (measurement_source_id, time DESC);

-- ---------------------------------------------------------------------------
-- 3. twin_sync_runs — audit log per replay / sync run
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_sync_runs (
    sync_run_id   UUID             PRIMARY KEY,
    adapter       TEXT,
    source_mode   TEXT,
    speed_factor  DOUBLE PRECISION,
    range_start   TIMESTAMPTZ,
    range_end     TIMESTAMPTZ,
    status        TEXT,
    rows_applied  JSONB,
    config        JSONB,
    started_at    TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ,
    error         TEXT
);

-- ---------------------------------------------------------------------------
-- 4. twin_checks — warn / fail check rows only (counters live in twin_sync_runs)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_checks (
    time                  TIMESTAMPTZ      NOT NULL,
    measurement_source_id INTEGER          NOT NULL
                              REFERENCES measurement_sources(measurement_source_id),
    check_name            TEXT             NOT NULL,
    status                TEXT             NOT NULL,
    observed              DOUBLE PRECISION,
    threshold             DOUBLE PRECISION,
    detail                TEXT,
    sync_run_id           UUID,
    PRIMARY KEY (time, measurement_source_id, check_name)
);

CREATE INDEX IF NOT EXISTS idx_twin_checks_ms_time
    ON twin_checks (measurement_source_id, time DESC);

-- ---------------------------------------------------------------------------
-- 5. twin_energy_balance — system-level energy balance hypotheses
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS twin_energy_balance (
    time              TIMESTAMPTZ      NOT NULL,
    hypothesis        TEXT             NOT NULL,
    main_vcb_kw       DOUBLE PRECISION,
    children_kw       DOUBLE PRECISION,
    residual_kw       DOUBLE PRECISION,
    residual_pct      DOUBLE PRECISION,
    children_present  INTEGER,
    children_expected INTEGER,
    sync_run_id       UUID,
    PRIMARY KEY (time, hypothesis)
);

CREATE INDEX IF NOT EXISTS idx_twin_eb_time
    ON twin_energy_balance (time DESC);
